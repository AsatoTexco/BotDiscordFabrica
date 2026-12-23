import asyncio
import logging
import time
from typing import Optional

import discord
from discord.ext import voice_recv
from discord.ext.voice_recv import rtp
from discord.ext.voice_recv.gateway import hook as voice_recv_hook
from discord.ext.voice_recv.opus import PacketDecoder, VoiceData
from discord.ext.voice_recv.reader import AudioReader
from discord.ext.voice_recv.router import PacketRouter
from discord.ext.voice_recv.sinks import AudioSink
from discord.utils import MISSING
from discord.voice_state import VoiceConnectionState

try:
    import davey  # type: ignore

    HAS_DAVEY = True
except ImportError:
    davey = None
    HAS_DAVEY = False

try:
    from nacl.exceptions import CryptoError
except ImportError:
    class CryptoError(Exception):
        pass


log = logging.getLogger("BotDC.VoiceManager")


def ensure_opus_loaded() -> bool:
    """Garante que a biblioteca libopus esteja carregada para decodificação/codificação de voz."""
    if discord.opus.is_loaded():
        return True

    try:
        discord.opus._load_default()
        if discord.opus.is_loaded():
            return True
    except Exception:
        pass

    for candidate in ("libopus.so.0", "libopus.so", "libopus-0.dll", "opus", "libopus.dylib"):
        try:
            discord.opus.load_opus(candidate)
            if discord.opus.is_loaded():
                return True
        except Exception:
            continue

    return discord.opus.is_loaded()


class DaveVoiceConnectionState(VoiceConnectionState):
    """VoiceConnectionState compatível com DAVE (davey 0.1.x e salvaguarda para 0.2.x)."""

    async def _execute_transition(self, transition_id: int) -> None:
        await super()._execute_transition(transition_id)
        if self.dave_session is not None and hasattr(self.dave_session, "execute_transition"):
            try:
                self.dave_session.execute_transition(transition_id)
            except Exception as exc:
                log.debug("Aviso ao executar transição DAVE %s: %s", transition_id, exc)


class DavePacketDecoder(PacketDecoder):
    """PacketDecoder resiliente a pacotes corrompidos ou de transição DAVE/Opus."""

    def __init__(self, router: PacketRouter, ssrc: int):
        super().__init__(router, ssrc)
        self._last_error_log: float = 0.0

    def _log_decode_error(self, exc: Exception) -> None:
        now = time.monotonic()
        if now - self._last_error_log >= 5.0:
            self._last_error_log = now
            log.debug("Pacote Opus descartado (ssrc=%s): %s", self.ssrc, exc)

    def _decode_packet(self, packet) -> tuple:
        assert self._decoder is not None

        if packet:
            payload = packet.decrypted_data
            if not payload:
                return packet, b""
            try:
                pcm = self._decoder.decode(payload, fec=False)
                return packet, pcm
            except discord.opus.OpusError as exc:
                self._log_decode_error(exc)
                return packet, b""
            except Exception as exc:
                self._log_decode_error(exc)
                return packet, b""

        # Pacote sintético (FEC / perda de pacote)
        next_packet = self._buffer.peek_next()
        try:
            if next_packet is not None and next_packet.decrypted_data:
                pcm = self._decoder.decode(next_packet.decrypted_data, fec=True)
            else:
                pcm = self._decoder.decode(None, fec=False)
            return packet, pcm
        except Exception as exc:
            self._log_decode_error(exc)
            return packet, b""


class DavePacketRouter(PacketRouter):
    """PacketRouter que utiliza DavePacketDecoder e isola falhas por pacote sem derrubar a escuta."""

    def get_decoder(self, ssrc: int) -> Optional[PacketDecoder]:
        with self._lock:
            decoder = self.decoders.get(ssrc)
            if decoder is None:
                decoder = self.decoders[ssrc] = DavePacketDecoder(self, ssrc)
            return decoder

    def _do_run(self) -> None:
        while not self._end_thread.is_set():
            self.waiter.wait()
            with self._lock:
                items = list(self.waiter.items)
                for decoder in items:
                    try:
                        data = decoder.pop_data()
                    except Exception as exc:
                        log.debug("Erro ao extrair dados do decoder (ssrc=%s): %s", decoder.ssrc, exc)
                        continue

                    if data is None:
                        continue

                    if not self.sink.wants_opus() and not data.pcm:
                        continue

                    try:
                        self.sink.write(data.source, data)
                    except Exception:
                        log.exception("Erro no sink ao processar pacote de áudio")


class DaveAudioReader(AudioReader):
    """AudioReader com descriptografia de transporte + padding RFC 3550 + descriptografia DAVE (E2EE)."""

    def __init__(self, sink: AudioSink, voice_client: "DaveVoiceRecvClient", *, after=None):
        super().__init__(sink, voice_client, after=after)
        # Substitui o PacketRouter padrão pelo roteador resiliente
        self.packet_router = DavePacketRouter(sink, self)
        self._last_dave_log: float = 0.0
        self._last_crypto_log: float = 0.0

    def _decrypt_rtp_with_resync(self, packet: rtp.RTPPacket) -> bytes:
        try:
            return self.decryptor.decrypt_rtp(packet)
        except CryptoError:
            current_key = getattr(self.voice_client, "secret_key", None)
            if current_key:
                try:
                    self.decryptor.update_secret_key(bytes(current_key))
                    return self.decryptor.decrypt_rtp(packet)
                except CryptoError:
                    pass
            raise

    def _decrypt_rtcp_with_resync(self, packet_data: bytes) -> bytes:
        try:
            return self.decryptor.decrypt_rtcp(packet_data)
        except CryptoError:
            current_key = getattr(self.voice_client, "secret_key", None)
            if current_key:
                try:
                    self.decryptor.update_secret_key(bytes(current_key))
                    return self.decryptor.decrypt_rtcp(packet_data)
                except CryptoError:
                    pass
            raise

    def _strip_rtp_padding(self, packet: rtp.RTPPacket, payload: bytes) -> bytes:
        if packet.padding and payload:
            pad_len = payload[-1]
            if 0 < pad_len <= len(payload):
                return payload[:-pad_len]
        return payload

    def _decrypt_dave_frame(self, packet: rtp.RTPPacket, payload: bytes) -> Optional[bytes]:
        if not payload:
            return None

        # Pela especificação DAVE, quadros de silêncio Opus não são criptografados E2EE.
        if payload == rtp.OPUS_SILENCE:
            return payload

        conn = getattr(self.voice_client, "_connection", None)
        dave_session = getattr(conn, "dave_session", None) if conn is not None else None
        dave_proto = getattr(conn, "dave_protocol_version", 0) if conn is not None else 0

        if dave_session is None or dave_proto <= 0 or not HAS_DAVEY:
            return payload

        user_id = self.voice_client._get_id_from_ssrc(packet.ssrc)
        if user_id is None:
            # SSRC ainda não foi mapeado via opcode SPEAKING; descarta sem poluir o Opus Decoder.
            return None

        if dave_session.ready:
            try:
                return dave_session.decrypt(user_id, davey.MediaType.audio, bytes(payload))
            except Exception as exc:
                try:
                    if dave_session.can_passthrough(user_id):
                        return payload
                except Exception:
                    pass

                now = time.monotonic()
                if now - self._last_dave_log >= 5.0:
                    self._last_dave_log = now
                    log.debug(
                        "Quadro DAVE ignorado durante transição/handshake (user_id=%s, ssrc=%s): %s",
                        user_id,
                        packet.ssrc,
                        exc,
                    )
                return None

        # Sessão DAVE ainda negociando chaves MLS: só aceita se estiver em passthrough
        try:
            if dave_session.can_passthrough(user_id):
                return payload
        except Exception:
            pass
        return None

    def callback(self, packet_data: bytes) -> None:
        if not packet_data or len(packet_data) < 12:
            return

        if self._is_ip_discovery_packet(packet_data):
            return

        rtp_packet = None
        rtcp_packet = None

        try:
            if not rtp.is_rtcp(packet_data):
                rtp_packet = rtp.decode_rtp(packet_data)
                decrypted = self._decrypt_rtp_with_resync(rtp_packet)
                decrypted = self._strip_rtp_padding(rtp_packet, decrypted)
                decrypted = self._decrypt_dave_frame(rtp_packet, decrypted)
                if decrypted is None:
                    return
                rtp_packet.decrypted_data = decrypted
            else:
                rtcp_packet = rtp.decode_rtcp(self._decrypt_rtcp_with_resync(packet_data))
        except CryptoError:
            now = time.monotonic()
            if now - self._last_crypto_log >= 5.0:
                self._last_crypto_log = now
                log.debug("CryptoError ao descriptografar pacote de voz (aguardando ressincronização de chave)")
            return
        except Exception as exc:
            log.debug("Pacote UDP ignorado ao desempacotar: %s", exc)
            return

        if rtcp_packet is not None:
            try:
                self.packet_router.feed_rtcp(rtcp_packet)
            except Exception as exc:
                log.debug("Erro ao processar RTCP: %s", exc)
        elif rtp_packet is not None:
            ssrc = rtp_packet.ssrc
            if ssrc not in self.voice_client._ssrc_to_id and rtp_packet.is_silence():
                return

            self.speaking_timer.notify(ssrc)
            try:
                self.packet_router.feed_rtp(rtp_packet)
            except Exception as exc:
                log.debug("Erro ao enfileirar RTP (ssrc=%s): %s", ssrc, exc)


class DaveVoiceRecvClient(voice_recv.VoiceRecvClient):
    """VoiceRecvClient corrigido para DAVE E2EE e desconexão segura quando não há reader ativo."""

    def create_connection_state(self) -> VoiceConnectionState:
        return DaveVoiceConnectionState(self, hook=voice_recv_hook)

    def _remove_ssrc(self, *, user_id: int) -> None:
        ssrc = self._id_to_ssrc.pop(user_id, None)
        if ssrc is not None:
            if self._reader and self._reader is not MISSING:
                try:
                    self._reader.speaking_timer.drop_ssrc(ssrc)
                except Exception:
                    pass
            self._ssrc_to_id.pop(ssrc, None)

    def listen(self, sink: AudioSink, *, after=None) -> None:
        if not self.is_connected():
            raise discord.ClientException("Não conectado a um canal de voz.")

        if not isinstance(sink, AudioSink):
            raise TypeError(f"sink precisa ser AudioSink, não {sink.__class__.__name__}")

        if self.is_listening():
            raise discord.ClientException("Já está recebendo áudio neste servidor.")

        if not ensure_opus_loaded():
            raise RuntimeError(
                "Biblioteca libopus não encontrada. Instale libopus (ex.: libopus0 no Linux) para captar voz."
            )

        self._reader = DaveAudioReader(sink, self, after=after)
        self._reader.start()


class VoiceManager:
    """Centraliza conexões de voz por servidor para evitar conflitos entre música, TTS, punição e transcrição."""

    def __init__(self, bot: discord.Client) -> None:
        self.bot = bot
        self._locks: dict[int, asyncio.Lock] = {}
        self._transcribing_channels: dict[int, int] = {}

    def _get_lock(self, guild_id: int) -> asyncio.Lock:
        lock = self._locks.get(guild_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[guild_id] = lock
        return lock

    def mark_transcribing(self, guild_id: int, channel_id: int) -> None:
        self._transcribing_channels[guild_id] = channel_id

    def clear_transcribing(self, guild_id: int) -> None:
        self._transcribing_channels.pop(guild_id, None)

    def is_transcribing(self, guild_id: int) -> bool:
        return guild_id in self._transcribing_channels

    def get_transcribing_channel_id(self, guild_id: int) -> Optional[int]:
        return self._transcribing_channels.get(guild_id)

    def stop_playback(self, vc: Optional[discord.VoiceProtocol]) -> None:
        """Para apenas a reprodução de áudio (música/TTS), preservando a captura de voz ativa."""
        if vc is None:
            return
        if hasattr(vc, "stop_playing"):
            try:
                vc.stop_playing()
                return
            except Exception:
                pass
        if hasattr(vc, "is_playing") and hasattr(vc, "is_paused"):
            if vc.is_playing() or vc.is_paused():
                vc.stop()

    async def ensure_connected(
        self,
        guild: discord.Guild,
        channel: discord.VoiceChannel,
        *,
        for_transcription: bool = False,
        allow_move_while_transcribing: bool = False,
        timeout: float = 20.0,
    ) -> tuple[Optional[DaveVoiceRecvClient], Optional[str]]:
        """
        Garante conexão de voz unificada via DaveVoiceRecvClient.
        Retorna (voice_client, mensagem_erro).
        """
        if not guild or not channel:
            return None, "Canal de voz inválido."

        async with self._get_lock(guild.id):
            ensure_opus_loaded()

            active_tx_channel = self._transcribing_channels.get(guild.id)
            if (
                active_tx_channel is not None
                and active_tx_channel != channel.id
                and not for_transcription
                and not allow_move_while_transcribing
            ):
                ch_obj = guild.get_channel(active_tx_channel)
                ch_name = ch_obj.name if ch_obj else str(active_tx_channel)
                return (
                    None,
                    f"🎙️ O bot está transcrevendo a call **{ch_name}** no momento. "
                    f"Entre nela ou abra `/transcrever` e clique em **Parar** antes de mover o bot para outro canal.",
                )

            vc = guild.voice_client

            if vc is not None:
                if vc.is_connected():
                    # Se precisar de recepção de áudio e o client atual não for DaveVoiceRecvClient, reconecta
                    if for_transcription and not isinstance(vc, DaveVoiceRecvClient):
                        self.stop_playback(vc)
                        try:
                            await vc.disconnect(force=True)
                        except Exception:
                            pass
                        vc = None
                    else:
                        if vc.channel and vc.channel.id != channel.id:
                            await vc.move_to(channel)
                            await asyncio.sleep(0.25)
                        return vc, None  # type: ignore[return-value]
                else:
                    try:
                        await vc.disconnect(force=True)
                    except Exception:
                        pass
                    vc = None

            try:
                new_vc = await channel.connect(
                    timeout=timeout,
                    reconnect=True,
                    self_deaf=False,
                    cls=DaveVoiceRecvClient,
                )
                if new_vc and new_vc.is_connected():
                    return new_vc, None
                return None, "Não foi possível estabelecer a conexão de voz."
            except Exception as exc:
                log.exception("Erro ao conectar no canal de voz %s (guild=%s)", channel.id, guild.id)
                return None, f"Erro ao conectar na call: `{exc}`"

    async def disconnect_if_idle(self, guild: discord.Guild, *, force: bool = False) -> bool:
        """
        Desconecta o bot do canal de voz caso não haja transcrição ativa (ou se force=True).
        Retorna True se desconectou, False se manteve a conexão para a transcrição.
        """
        if not guild:
            return False

        async with self._get_lock(guild.id):
            vc = guild.voice_client
            if vc is None:
                return False

            if not force and self.is_transcribing(guild.id):
                self.stop_playback(vc)
                return False

            if hasattr(vc, "is_listening") and vc.is_listening():
                try:
                    vc.stop_listening()
                except Exception:
                    pass

            self.stop_playback(vc)
            self.clear_transcribing(guild.id)
            try:
                await vc.disconnect(force=force)
            except Exception:
                pass
            return True
