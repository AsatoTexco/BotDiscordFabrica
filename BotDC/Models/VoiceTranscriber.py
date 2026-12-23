import asyncio
import datetime
import io
import logging
import os
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Callable, Optional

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
        dt = datetime.datetime.fromtimestamp(self.timestamp).strftime("%H:%M:%S")
        return f"[{dt}] {self.display_name}: {self.text}"


@dataclass
class _UserAudioState:
    preroll: deque[bytes] = field(default_factory=lambda: deque(maxlen=10))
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

        self.rms_threshold: float = _env_float("WHISPER_RMS_THRESHOLD", 280.0, 40.0, 5000.0)
        self.silence_sec: float = _env_int("WHISPER_SILENCE_MS", 750, 250, 4000) / 1000.0
        self.min_speech_sec: float = _env_int("WHISPER_MIN_SPEECH_MS", 450, 200, 3000) / 1000.0
        self.max_utterance_sec: float = _env_float("WHISPER_MAX_UTTERANCE_SEC", 18.0, 5.0, 45.0)
        self.min_active_frames: int = 4  # ~80ms acima do gate de ruído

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
    """Gerencia uma sessão ativa de transcrição em tempo real para um servidor Discord."""

    def __init__(
        self,
        *,
        bot: discord.Client,
        guild: discord.Guild,
        voice_channel: discord.VoiceChannel,
        text_channel: discord.abc.Messageable,
        engine: LocalWhisperEngine,
        language: Optional[str] = None,
        ignore_bots: bool = True,
    ) -> None:
        self.bot = bot
        self.guild = guild
        self.voice_channel = voice_channel
        self.text_channel = text_channel
        self.engine = engine
        self.language = language
        self.ignore_bots = ignore_bots

        self.started_at: float = time.time()
        self.active: bool = False
        self.history: list[TranscriptEntry] = []
        self.speakers_seen: set[int] = set()

        self._loop: asyncio.AbstractEventLoop = asyncio.get_running_loop()
        self._audio_queue: asyncio.Queue[Optional[UtteranceChunk]] = asyncio.Queue(maxsize=64)
        self._publish_queue: asyncio.Queue[Optional[TranscriptEntry]] = asyncio.Queue(maxsize=128)
        self._name_cache: dict[int, str] = {}

        self._sink: Optional[TranscriptionAudioSink] = None
        self._tasks: list[asyncio.Task] = []
        self._empty_task: Optional[asyncio.Task] = None

        self._last_bot_msg: Optional[discord.Message] = None
        self._last_bot_speaker_id: Optional[int] = None
        self._last_bot_msg_time: float = 0.0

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
            asyncio.create_task(self._publisher_loop(), name=f"tx-publish-{self.guild.id}"),
        ]

    async def stop(self, vc: Optional[discord.VoiceProtocol] = None) -> None:
        if not self.active:
            return
        self.active = False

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

        # Sinaliza encerramento ordenado das filas
        try:
            self._audio_queue.put_nowait(None)
        except asyncio.QueueFull:
            pass

        for task in self._tasks:
            if task.get_name().startswith("tx-silence-"):
                task.cancel()

        # Aguarda brevemente transcrições pendentes terminarem para não perder a última frase
        pending_workers = [t for t in self._tasks if not t.get_name().startswith("tx-silence-")]
        if pending_workers:
            done, pending = await asyncio.wait(pending_workers, timeout=4.0)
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

        # Tenta localizar nos membros da call atual (funciona mesmo sem privileged Members Intent)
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
                    await self._publish_queue.put(entry)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    log.exception("Erro ao transcrever fala do usuário %s: %s", chunk.user_id, exc)
        except asyncio.CancelledError:
            pass
        finally:
            try:
                self._publish_queue.put_nowait(None)
            except asyncio.QueueFull:
                pass

    async def _publisher_loop(self) -> None:
        no_mentions = discord.AllowedMentions.none()

        try:
            while True:
                first = await self._publish_queue.get()
                if first is None:
                    break

                batch: list[TranscriptEntry] = [first]
                # Agrupa falas que chegam quase ao mesmo tempo (evita rate limit do Discord)
                deadline = time.monotonic() + 0.45
                while len(batch) < 8:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    try:
                        nxt = await asyncio.wait_for(self._publish_queue.get(), timeout=remaining)
                    except asyncio.TimeoutError:
                        break
                    if nxt is None:
                        await self._send_batch(batch, no_mentions)
                        return
                    batch.append(nxt)

                await self._send_batch(batch, no_mentions)
        except asyncio.CancelledError:
            pass

    async def _send_batch(
        self,
        batch: list[TranscriptEntry],
        allowed_mentions: discord.AllowedMentions,
    ) -> None:
        if not batch:
            return

        # Se apenas o mesmo usuário continuou falando em < 15s e ninguém mais mandou mensagem no canal, edita a última msg
        if (
            len(batch) == 1
            and self._last_bot_msg is not None
            and self._last_bot_speaker_id == batch[0].user_id
            and (time.monotonic() - self._last_bot_msg_time) <= 15.0
            and getattr(self.text_channel, "last_message_id", None) == self._last_bot_msg.id
        ):
            candidate = f"{self._last_bot_msg.content} {batch[0].text}"
            if len(candidate) <= 1850:
                try:
                    await self._last_bot_msg.edit(content=candidate, allowed_mentions=allowed_mentions)
                    self._last_bot_msg_time = time.monotonic()
                    return
                except discord.DiscordException:
                    self._last_bot_msg = None

        # Agrupa falas consecutivas do mesmo usuário dentro do mesmo lote
        merged_lines: list[tuple[int, str, str]] = []
        for entry in batch:
            if merged_lines and merged_lines[-1][0] == entry.user_id:
                uid, uname, prev_txt = merged_lines[-1]
                merged_lines[-1] = (uid, uname, f"{prev_txt} {entry.text}")
            else:
                merged_lines.append((entry.user_id, entry.display_name, entry.text))

        chunks_to_send: list[tuple[Optional[int], str]] = []
        current_buf = ""
        current_single_uid: Optional[int] = None

        for uid, uname, txt in merged_lines:
            safe_name = discord.utils.escape_markdown(uname)
            line = f"🎙️ **{safe_name}:** {txt}"
            if len(line) > 1900:
                line = line[:1897] + "..."

            if not current_buf:
                current_buf = line
                current_single_uid = uid
            elif len(current_buf) + 1 + len(line) <= 1900:
                current_buf = f"{current_buf}\n{line}"
                current_single_uid = None
            else:
                chunks_to_send.append((current_single_uid, current_buf))
                current_buf = line
                current_single_uid = uid

        if current_buf:
            chunks_to_send.append((current_single_uid, current_buf))

        for single_uid, content in chunks_to_send:
            try:
                sent = await self.text_channel.send(content=content, allowed_mentions=allowed_mentions)
                if single_uid is not None:
                    self._last_bot_msg = sent
                    self._last_bot_speaker_id = single_uid
                    self._last_bot_msg_time = time.monotonic()
                else:
                    self._last_bot_msg = None
                    self._last_bot_speaker_id = None
            except discord.DiscordException as exc:
                log.warning("Falha ao enviar transcrição no canal: %s", exc)
                self._last_bot_msg = None

    def export_txt(self) -> tuple[str, bytes]:
        dt_str = datetime.datetime.fromtimestamp(self.started_at).strftime("%Y-%m-%d_%H-%M")
        safe_ch = "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in self.voice_channel.name)[:30]
        filename = f"transcricao_{safe_ch}_{dt_str}.txt"

        header = [
            f"Transcrição da call: {self.voice_channel.name} ({self.guild.name})",
            f"Início: {datetime.datetime.fromtimestamp(self.started_at).strftime('%d/%m/%Y %H:%M:%S')}",
            f"Total de falas: {len(self.history)}",
            "=" * 60,
            "",
        ]
        lines = [entry.format_txt_line() for entry in self.history]
        if not lines:
            lines = ["(Nenhuma fala captada até o momento.)"]

        payload = "\n".join(header + lines).encode("utf-8")
        return filename, payload

    def get_text_for_summary(self, max_chars: int = 10000) -> str:
        lines = [f"{e.display_name}: {e.text}" for e in self.history]
        joined = "\n".join(lines)
        if len(joined) > max_chars:
            joined = joined[-max_chars:]
        return joined

    def elapsed_str(self) -> str:
        secs = int(max(0, time.time() - self.started_at))
        mins, rem = divmod(secs, 60)
        hrs, mins = divmod(mins, 60)
        if hrs > 0:
            return f"{hrs}h {mins:02d}m {rem:02d}s"
        return f"{mins}m {rem:02d}s"


class TranscriberControlView(discord.ui.View):
    """Botões interativos para controlar a transcrição direto no chat."""

    def __init__(self, manager: "VoiceTranscriberManager", guild_id: int) -> None:
        super().__init__(timeout=None)
        self.manager = manager
        self.guild_id = guild_id

    @discord.ui.button(label="Parar Transcrição", style=discord.ButtonStyle.danger, emoji="⏹")
    async def btn_stop(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=False, thinking=True)
        ok, msg = await self.manager.stop_session(interaction.guild, disconnect=True)
        if ok:
            for item in self.children:
                if getattr(item, "label", "") == "Parar Transcrição":
                    item.disabled = True
            try:
                await interaction.message.edit(view=self)
            except Exception:
                pass
        await interaction.followup.send(msg)

    @discord.ui.button(label="Exportar .txt", style=discord.ButtonStyle.secondary, emoji="📄")
    async def btn_export(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=False, thinking=True)
        exported = self.manager.export_session(self.guild_id)
        if not exported:
            await interaction.followup.send("Não há transcrição disponível neste servidor para exportar.")
            return
        filename, data = exported
        await interaction.followup.send(
            content=f"📄 Arquivo da transcrição gerado (**{filename}**):",
            file=discord.File(io.BytesIO(data), filename=filename),
        )

    @discord.ui.button(label="Resumir Call", style=discord.ButtonStyle.primary, emoji="🧠")
    async def btn_summary(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=False, thinking=True)
        resumo = await self.manager.summarize_session(self.guild_id)
        if not resumo:
            await interaction.followup.send("Ainda não há falas suficientes captadas para gerar um resumo!")
            return
        embed = discord.Embed(
            title="🧠 Resumo da Call",
            description=resumo[:4000],
            color=0x00E5FF,
        )
        embed.set_footer(text=f"Solicitado por {interaction.user.display_name}")
        await interaction.followup.send(embed=embed)


class VoiceTranscriberManager:
    """Coordena sessões de transcrição por servidor, modelo Whisper local e ciclo de vida na call."""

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

    def get_session(self, guild_id: int) -> Optional[TranscriptionSession]:
        return self.sessions.get(guild_id)

    def get_latest_session(self, guild_id: int) -> Optional[TranscriptionSession]:
        return self.sessions.get(guild_id) or self.last_finished_sessions.get(guild_id)

    async def start_session(
        self,
        *,
        guild: discord.Guild,
        voice_channel: discord.VoiceChannel,
        text_channel: discord.abc.Messageable,
        language: Optional[str] = None,
        ignore_bots: bool = True,
    ) -> tuple[bool, str, Optional[TranscriptionSession]]:
        if guild.id in self.sessions:
            existing = self.sessions[guild.id]
            return (
                False,
                f"🎙️ Já existe uma transcrição ativa na call **{existing.voice_channel.name}** "
                f"(enviando em <#{getattr(existing.text_channel, 'id', 0)}>). Use `/transcrever parar` primeiro.",
                existing,
            )

        # Carrega e aquece o modelo Whisper local antes de começar a escutar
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

        session = TranscriptionSession(
            bot=self.bot,
            guild=guild,
            voice_channel=voice_channel,
            text_channel=text_channel,
            engine=self.engine,
            language=language,
            ignore_bots=ignore_bots,
        )

        try:
            await session.start(vc)
        except Exception as exc:
            self.voice_manager.clear_transcribing(guild.id)
            return False, f"❌ Não foi possível iniciar a captura de voz: `{exc}`", None

        self.sessions[guild.id] = session
        self.voice_manager.mark_transcribing(guild.id, voice_channel.id)

        lang_label = (language or os.getenv("WHISPER_LANGUAGE", "pt")).upper()
        info_msg = (
            f"🎙️ Transcrição iniciada em **{voice_channel.name}**!\n"
            f"• **Modelo local:** `{model_name}` (`{device.upper()}` / `{compute_type}`)\n"
            f"• **Idioma:** `{lang_label}`"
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
            # Só desconecta se não estiver tocando música no momento
            is_playing = hasattr(vc, "is_playing") and (vc.is_playing() or vc.is_paused())
            if not is_playing:
                await self.voice_manager.disconnect_if_idle(guild, force=True)

        extra = f" ({reason})" if reason else ""
        return (
            True,
            f"⏹ Transcrição encerrada em **{session.voice_channel.name}**{extra}.\n"
            f"• **Duração:** `{session.elapsed_str()}` | **Falas captadas:** `{len(session.history)}` "
            f"| **Participantes:** `{len(session.speakers_seen)}`\n"
            f"💡 Você ainda pode usar `/transcrever exportar` ou `/transcrever resumo` para esta sessão.",
        )

    def export_session(self, guild_id: int) -> Optional[tuple[str, bytes]]:
        session = self.get_latest_session(guild_id)
        if session is None:
            return None
        return session.export_txt()

    async def summarize_session(self, guild_id: int) -> Optional[str]:
        session = self.get_latest_session(guild_id)
        if session is None or not session.history:
            return None

        transcript_text = session.get_text_for_summary()
        if not transcript_text.strip():
            return None

        if self.summary_generator is None:
            return transcript_text[:3500]

        prompt = (
            "Você recebeu a transcrição automática de uma chamada de voz no Discord. "
            "Faça um resumo claro, organizado em tópicos curtos em português do Brasil, destacando:\n"
            "1. Principais assuntos discutidos\n"
            "2. Decisões, combinados ou pontos engraçados relevantes\n"
            "Seja direto e fiel ao que foi dito:\n\n"
            f"{transcript_text}"
        )
        return await self.summary_generator(prompt)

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

        # 1. O próprio bot foi desconectado ou movido externamente
        if self.bot.user and member.id == self.bot.user.id:
            if after.channel is None:
                ok, msg = await self.stop_session(guild, disconnect=False, reason="bot desconectado da call")
                if ok:
                    try:
                        await session.text_channel.send(msg)
                    except discord.DiscordException:
                        pass
                return

            if before.channel and after.channel and before.channel.id != after.channel.id:
                session.voice_channel = after.channel
                self.voice_manager.mark_transcribing(guild.id, after.channel.id)
                try:
                    await session.text_channel.send(
                        f"🔄 Bot movido para **{after.channel.name}** — transcrição continuando na nova call."
                    )
                except discord.DiscordException:
                    pass
                return

        # 2. Um participante saiu da call monitorada: faz flush da última fala e checa se a call ficou vazia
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
                ok, msg = await self.stop_session(
                    guild,
                    disconnect=True,
                    reason="todos os membros saíram da call",
                )
                if ok:
                    try:
                        await session.text_channel.send(msg)
                    except discord.DiscordException:
                        pass
        except asyncio.CancelledError:
            pass
