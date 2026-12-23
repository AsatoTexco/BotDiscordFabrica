import datetime
import logging
import os
import re
import time
from typing import Callable, Optional

import discord

try:
    from zoneinfo import ZoneInfo

    BRASILIA_TZ: datetime.tzinfo = ZoneInfo("America/Sao_Paulo")
except Exception:
    BRASILIA_TZ = datetime.timezone(datetime.timedelta(hours=-3))

log = logging.getLogger("BotDC.ConfessionManager")

DEFAULT_COOLDOWN_MINUTES = 15
DEFAULT_MAX_CHARS = 800
MIN_CONFESSION_CHARS = 5

_EXCESS_NEWLINES_RE = re.compile(r"\n{3,}")
_EXCESS_SPACES_RE = re.compile(r"[ \t]{2,}")

# Paleta sutil de cores noturnas/misteriosas que alternam por confissão
_EMBED_COLORS = (
    0x8B5CF6,  # Roxo
    0x6366F1,  # Índigo
    0xEC4899,  # Rosa escuro
    0x0EA5E9,  # Azul petróleo
    0xA855F7,  # Violeta
)


def _format_remaining(seconds: float) -> str:
    secs = max(1, int(round(seconds)))
    mins, rem = divmod(secs, 60)
    hrs, mins = divmod(mins, 60)
    if hrs > 0:
        return f"{hrs}h {mins:02d}m {rem:02d}s"
    if mins > 0:
        return f"{mins}m {rem:02d}s"
    return f"{rem}s"


def sanitize_confession_text(text: str) -> str:
    """Limpa excesso de espaços e quebras de linha para evitar flood visual no canal."""
    cleaned = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    cleaned = _EXCESS_NEWLINES_RE.sub("\n\n", cleaned)
    cleaned = _EXCESS_SPACES_RE.sub(" ", cleaned)
    return cleaned


class ConfessionModal(discord.ui.Modal):
    """Formulário privado para enviar confissões anônimas direto pelo Discord."""

    def __init__(self, manager: "ConfessionManager") -> None:
        max_chars = manager.get_max_chars()
        super().__init__(title="🤫 Enviar Confissão Anônima")
        self.manager = manager

        self.confession_input = discord.ui.TextInput(
            label="Sua confissão (100% anônima)",
            style=discord.TextStyle.paragraph,
            placeholder="Escreva sua confissão aqui... (Você também pode mandar direto no privado do bot!)",
            required=True,
            min_length=MIN_CONFESSION_CHARS,
            max_length=min(max_chars, 4000),
        )
        self.add_item(self.confession_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        _, feedback = await self.manager.submit_confession(
            user=interaction.user,
            raw_text=self.confession_input.value,
        )
        await interaction.followup.send(feedback, ephemeral=True)


class ConfessionView(discord.ui.View):
    """Botão persistente anexado às confissões para qualquer membro confessar anonimamente."""

    def __init__(self, manager: "ConfessionManager") -> None:
        super().__init__(timeout=None)
        self.manager = manager

    @discord.ui.button(
        label="Confessar anonimamente",
        style=discord.ButtonStyle.secondary,
        emoji="🤫",
        custom_id="botdc:confissao:abrir_modal",
    )
    async def btn_confess(self, interaction: discord.Interaction, button: discord.ui.Button):
        remaining = self.manager.get_cooldown_remaining(interaction.user.id)
        if remaining > 0:
            await interaction.response.send_message(
                f"⏳ Calma lá! Você já enviou uma confissão recentemente.\n"
                f"Aguarde **{_format_remaining(remaining)}** para enviar outra.",
                ephemeral=True,
            )
            return

        await interaction.response.send_modal(ConfessionModal(self.manager))


class ConfessionManager:
    """Gerencia confissões anônimas via DM (privado do bot), /confissao e botão interativo."""

    def __init__(
        self,
        bot: discord.Client,
        fallback_channel_id_getter: Optional[Callable[[], int]] = None,
    ) -> None:
        self.bot = bot
        self._fallback_channel_id_getter = fallback_channel_id_getter

        self._last_sent_at: dict[int, float] = {}
        self._in_flight: set[int] = set()
        self._counter: int = 0

    def get_channel_id(self) -> Optional[int]:
        raw = os.getenv("CONFISSAO_CHANNEL_ID", "").strip()
        if raw.isdigit():
            return int(raw)
        if self._fallback_channel_id_getter is not None:
            fallback_id = self._fallback_channel_id_getter()
            if fallback_id:
                return fallback_id
        return None

    def get_cooldown_seconds(self) -> int:
        raw = os.getenv("CONFISSAO_COOLDOWN_MINUTES", str(DEFAULT_COOLDOWN_MINUTES)).strip()
        try:
            minutes = max(1, min(1440, int(raw)))
        except ValueError:
            minutes = DEFAULT_COOLDOWN_MINUTES
        return minutes * 60

    def get_cooldown_minutes(self) -> int:
        return self.get_cooldown_seconds() // 60

    def get_max_chars(self) -> int:
        raw = os.getenv("CONFISSAO_MAX_CHARS", str(DEFAULT_MAX_CHARS)).strip()
        try:
            return max(50, min(3500, int(raw)))
        except ValueError:
            return DEFAULT_MAX_CHARS

    def get_cooldown_remaining(self, user_id: int) -> float:
        last = self._last_sent_at.get(user_id)
        if last is None:
            return 0.0
        elapsed = time.time() - last
        remaining = self.get_cooldown_seconds() - elapsed
        return max(0.0, remaining)

    async def _resolve_target_channel(self) -> Optional[discord.TextChannel]:
        channel_id = self.get_channel_id()
        if not channel_id:
            return None

        channel = self.bot.get_channel(channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(channel_id)
            except discord.DiscordException as exc:
                log.warning("Não foi possível obter o canal de confissões %s: %s", channel_id, exc)
                return None

        if isinstance(channel, (discord.TextChannel, discord.Thread)):
            return channel  # type: ignore[return-value]
        return None

    async def _is_guild_member(self, guild: Optional[discord.Guild], user_id: int) -> bool:
        if guild is None:
            return True
        if guild.get_member(user_id) is not None:
            return True
        try:
            member = await guild.fetch_member(user_id)
            return member is not None
        except discord.NotFound:
            return False
        except discord.DiscordException:
            # Se falhar por permissão transitória, não bloqueia indevidamente
            return True

    def build_confession_embed(self, number: int, text: str) -> discord.Embed:
        quoted = "\n".join(f"> {line}" if line else ">" for line in text.splitlines())
        color = _EMBED_COLORS[(number - 1) % len(_EMBED_COLORS)]

        embed = discord.Embed(
            title=f"🤫 Confissão Anônima #{number}",
            description=quoted[:4000],
            color=color,
            timestamp=datetime.datetime.now(BRASILIA_TZ),
        )
        embed.set_footer(
            text="100% anônimo • Mande no privado do bot, use /confissao ou clique no botão abaixo"
        )
        return embed

    async def submit_confession(
        self,
        *,
        user: discord.abc.User,
        raw_text: str,
    ) -> tuple[bool, str]:
        """Valida, aplica cooldown de 15 min e publica a confissão anonimamente no canal configurado."""
        if user.bot:
            return False, ""

        if user.id in self._in_flight:
            return False, "⏳ Aguarde um instante, sua confissão anterior ainda está sendo enviada."

        remaining = self.get_cooldown_remaining(user.id)
        if remaining > 0:
            return (
                False,
                f"⏳ Calma lá! Você já enviou uma confissão recentemente.\n"
                f"Aguarde **{_format_remaining(remaining)}** para enviar outra "
                f"(intervalo de **{self.get_cooldown_minutes()} min**).",
            )

        cleaned = sanitize_confession_text(raw_text)
        max_chars = self.get_max_chars()

        if len(cleaned) < MIN_CONFESSION_CHARS:
            return (
                False,
                f"⚠️ Sua confissão está muito curta! Escreva pelo menos **{MIN_CONFESSION_CHARS} caracteres** de texto.",
            )

        if len(cleaned) > max_chars:
            return (
                False,
                f"⚠️ Sua confissão passou do limite de caracteres!\n"
                f"Você escreveu **{len(cleaned)}** caracteres, mas o máximo permitido é **{max_chars}**.\n"
                "*(Seu tempo limite não foi gasto — basta encurtar e enviar novamente.)*",
            )

        target_channel = await self._resolve_target_channel()
        if target_channel is None:
            return (
                False,
                "❌ O canal de confissões não está configurado ou não foi encontrado. "
                "Peça para um administrador definir `CONFISSAO_CHANNEL_ID` no `.env`.",
            )

        target_guild = getattr(target_channel, "guild", None)
        if not await self._is_guild_member(target_guild, user.id):
            return (
                False,
                "🚫 Apenas membros do servidor podem enviar confissões para este canal.",
            )

        self._in_flight.add(user.id)
        try:
            number = self._counter + 1
            embed = self.build_confession_embed(number, cleaned)
            view = ConfessionView(self)

            sent_msg = await target_channel.send(
                embed=embed,
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )

            self._counter = number
            self._last_sent_at[user.id] = time.time()

            for emoji in ("👀", "🔥"):
                try:
                    await sent_msg.add_reaction(emoji)
                except discord.DiscordException:
                    break

            cooldown_min = self.get_cooldown_minutes()
            return (
                True,
                f"✅ **Confissão #{number} enviada anonimamente** em <#{target_channel.id}>!\n"
                f"🔒 Sua identidade foi totalmente ocultada.\n"
                f"⏳ Próxima confissão liberada em **{cooldown_min} minutos**.",
            )
        except discord.Forbidden:
            return (
                False,
                "❌ Não tenho permissão para enviar mensagens no canal de confissões configurado.",
            )
        except discord.DiscordException as exc:
            log.exception("Erro ao enviar confissão no canal %s", getattr(target_channel, "id", None))
            return False, f"❌ Erro ao publicar confissão: `{exc}`"
        finally:
            self._in_flight.discard(user.id)

    async def handle_dm_message(self, message: discord.Message) -> None:
        """Processa qualquer mensagem recebida no privado (DM) do bot exclusivamente como confissão anônima."""
        if message.author.bot or message.guild is not None:
            return

        content = (message.content or "").strip()
        if not content:
            try:
                await message.reply(
                    "🤫 Este privado é exclusivo para **confissões anônimas em texto**!\n"
                    f"Envie uma mensagem de texto (entre **{MIN_CONFESSION_CHARS}** e **{self.get_max_chars()}** caracteres) "
                    "e eu vou publicá-la anonimamente no servidor.",
                    mention_author=False,
                )
            except discord.DiscordException:
                pass
            return

        _, feedback = await self.submit_confession(user=message.author, raw_text=content)
        if feedback:
            try:
                await message.reply(feedback, mention_author=False)
            except discord.DiscordException:
                pass
