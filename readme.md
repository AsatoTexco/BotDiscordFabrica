# 🤖 BotDC — Bot Multifuncional para Discord

Bot completo para servidores de Discord desenvolvido em Python (`discord.py`), incluindo **transcrição de voz em tempo real com Whisper local (Vulkan para AMD RX 580 / NVIDIA no Docker Compose ou CUDA/CPU local)**, **player de música do YouTube**, **inteligência artificial para chat e voz (TTS)**, **desafios de maratonas de programação**, **jogos e utilitários de moderação**, além de um **painel web local na porta 8022** para gerenciar todas as chaves e senhas do `.env`.

---

## 🚀 Funcionalidades

### 🎙️ Transcrição de Voz (Whisper Local — Modo Silencioso)
* `/transcrever` — Abre o **painel unificado interativo** com todos os controles em um único lugar (não escreve mensagens no chat automaticamente):
  * **🌐 Seletor de Idioma:** Português (`pt`), Inglês (`en`), Espanhol (`es`) ou Automático (`auto`).
  * **🎙️ Iniciar / ⏹ Parar / 🔄 Atualizar:** Entra na sua call (com suporte ao protocolo DAVE E2EE), transcreve silenciosamente em memória e mostra estatísticas ao vivo (modelo, hardware, latência, duração, falas e tamanho estimado).
  * **💬 Ver Últimas:** Exibe as últimas falas captadas de forma privada (ephemeral).
  * **📄 Exportar .txt:** Exporta o histórico completo em `.txt` UTF-8 (com compactação automática em `.zip` ou divisão em partes caso um arquivo extremo exceda o limite de upload do servidor).
  * **🧠 Resumir Call:** Gera resumo inteligente com IA (com resumo hierárquico em blocos para calls longas de várias horas).
  * Encerramento automático após 15 s caso todos saiam da call.

### 🎵 Sistema de Música (YouTube)
* `/play <busca ou link>` — Busca no YouTube, adiciona à fila e toca no canal de voz.
* `/pause` e `/resume` — Pausa e retoma a reprodução sem perder a posição.
* `/next` — Pula para a próxima faixa da fila.
* `/queue` — Exibe a fila atual com indicador da faixa em reprodução.
* `/stop` — Interrompe a reprodução, limpa a fila e desconecta o bot.
* **Controles Interativos:** Botões rápidos na mensagem do player (◀, ⏸, ▶, ⏭, ⏹, 💠).

### 🧠 Inteligência Artificial & Voz
* `/chat <pergunta>` — Responde perguntas com IA (EdenAI com fallback inteligente gratuito).
* `/voice <pergunta>` — Responde por voz diretamente no canal de áudio com TTS e gírias temáticas.
* `/conselho` — Gera conselhos aleatórios para o dia a dia.
* `/piada` — Gera piadas engraçadas e de programação.

### 💻 Desafios de Programação
* `/ex` — Gera desafios reais de maratonas de programação (Senac) e do Codewars formatados em Embeds com enunciados e nível de dificuldade.

### 🛡️ Utilitários & Moderação
* `/d <lados>` — Rola dados personalizados (ex: d6, d20, d100).
* `/img <termo>` — Gera imagens dinâmicas por IA baseadas na descrição informada.
* `/plagio <membro>` — Exibe o avatar em alta resolução de um usuário.
* `/punish <membro> <minutos>` — Prende o membro em canal disciplinar com sirene policial.
* `/free <membro>` — Liberta o membro e o retorna ao canal de origem.
* `/stroll <membro>` — Faz o membro passear temporariamente pelos canais de voz.
* `/fofoca <mensagem>` — Plantão anônimo falado na call mais cheia.
* `/confissao [mensagem]` — Envia uma confissão 100% anônima no chat configurado (também funciona enviando qualquer mensagem direto no privado/DM do bot, com limite de caracteres e cooldown de 15 minutos por usuário).
* `/commands` — Guia completo de todos os comandos disponíveis.

---

## 🔐 Gerenciador Local de Senhas (.env)

O projeto inclui uma interface web integrada para facilitar a visualização e alteração de todas as variáveis de ambiente sem precisar editar arquivos manualmente no servidor:

* **URL:** `http://localhost:8022`
* **Senha padrão:** `admin123` (configurável pela variável `MASTER_PASSWORD`)
* **Recursos do Painel:**
  * Todas as variáveis do `.env` já listadas e abertas para edição (`TOKEN`, `EDENAI_API_KEY`, etc.).
  * Botão **"Salvar Todas as Senhas"** para aplicar modificações de uma só vez.
  * Botão **"👁 Alternar Ocultar/Mostrar"** e cópia rápida de tokens.
  * Adicionar novas variáveis personalizadas ou remover chaves com 1 clique.
  * Atualização instantânea dos arquivos e do processo em tempo real.

---

## 🛠️ Variáveis de Ambiente (`.env`)

Crie um arquivo `.env` na raiz do projeto (use `.env.example` como base):

```env
TOKEN=seu_discord_bot_token_aqui
EDENAI_API_KEY=sua_chave_edenai_aqui
MASTER_PASSWORD=sua_senha_do_painel_web
DONOS=seu_usuario_discord
PROTECTED_USERS=408471589366136833,asatotexco
GUILD_IDS=
STARTUP_CHANNEL_ID=
PRISAO_CHANNEL_ID=
```

| Variável | Descrição | Padrão / Obrigatório |
| :--- | :--- | :---: |
| `TOKEN` | Token do Bot gerado no Discord Developer Portal | **Obrigatório** |
| `MASTER_PASSWORD` | Senha para acessar o gerenciador em `http://localhost:8022` | `admin123` |
| `EDENAI_API_KEY` | Chave de API da EdenAI (possui fallback gratuito) | Opcional |
| `DONOS` | Nomes de usuário do Discord com permissão total | Opcional |
| `PROTECTED_USERS` | IDs ou nomes de usuários imunes a `/stroll` e `/punish` (reverte punição) | `408471589366136833,asatotexco` |
| `GUILD_IDS` | IDs dos servidores para registrar comandos slash | Opcional |
| `STARTUP_CHANNEL_ID` | Canal de texto para mensagem de inicialização | Opcional |
| `PRISAO_CHANNEL_ID` | Canal de voz de detenção do comando `/punish` | Opcional |
| `CONFISSAO_CHANNEL_ID` | Canal de texto onde as confissões anônimas são postadas (padrão: `STARTUP_CHANNEL_ID`) | Opcional |
| `CONFISSAO_COOLDOWN_MINUTES` | Tempo mínimo em minutos entre confissões do mesmo usuário | `15` |
| `CONFISSAO_MAX_CHARS` | Limite máximo de caracteres por confissão anônima | `800` |
| `WHISPER_BACKEND` | Motor de transcrição (`auto`, `vulkan` ou `faster-whisper`) | `auto` |
| `WHISPER_SERVER_URL` | Endpoint do container `whisper.cpp` Vulkan (automático no Docker Compose) | `http://whisper:8080` (Docker) |
| `WHISPER_MODEL` | Modelo local (`tiny`, `base`, `small`, `medium`, `large-v3-turbo`) | `large-v3-turbo` |
| `WHISPER_DEVICE` | Hardware de inferência (`auto`, `vulkan`, `cuda` ou `cpu`) | `auto` |
| `WHISPER_COMPUTE_TYPE` | Precisão do `faster-whisper` (`auto`, `float16`, `int8`) | `auto` |
| `WHISPER_FLASH_ATTN` | Flash Attention no `whisper.cpp` Vulkan (`false` recomendado na AMD RX 580 Polaris) | `false` |
| `WHISPER_CPU_THREADS` | Núcleos de CPU usados se rodar sem GPU | `6` |
| `WHISPER_LANGUAGE` | Idioma padrão da transcrição (`pt`, `en`, `es`, `auto`) | `pt` |

---

## 🐳 Como Executar com Docker (Recomendado — Ubuntu Server + GPU AMD/Vulkan ou CPU)

O `docker-compose.yml` sobe **dois serviços**:
* **`whisper` (`Dockerfile.whisper`)**: compila o `whisper.cpp` com **Vulkan + Mesa RADV** (Ubuntu 24.04), mapeia `/dev/dri` para acelerar na GPU (ex.: **AMD RX 580 2048SP 8 GB** no Ubuntu Server 22.04) e faz fallback automático para CPU AVX2 caso não exista GPU física. O modelo GGML (`ggml-small.bin`, etc.) é baixado automaticamente para `./models_cache` no primeiro boot.
* **`bot` (`Dockerfile`)**: o bot Discord conectado ao serviço `http://whisper:8080`.

### 1. Configure as variáveis
Copie o exemplo para criar seu `.env`:
```bash
cp .env.example .env
```

### 2. Inicie os containers
```bash
docker compose up -d --build
```
*(No primeiro build, o `Dockerfile.whisper` compila o `whisper.cpp` com Vulkan e baixa o modelo escolhido em `./models_cache`.)*

### 3. Gerenciamento
* Verificar se a GPU Vulkan foi detectada nos logs do servidor Whisper:
  ```bash
  docker compose logs -f whisper
  ```
* Ver logs do bot em tempo real:
  ```bash
  docker compose logs -f bot
  ```
* Parar os containers:
  ```bash
  docker compose down
  ```

O bot estará online no Discord e o painel de senhas acessível em `http://localhost:8022`.

---

## 💻 Execução Local (Sem Docker)

### Pré-requisitos
* **Python 3.11+**
* **FFmpeg** instalado e adicionado ao `PATH` do sistema

### Passo a passo
1. Clone o repositório e acesse a pasta:
   ```bash
   git clone <URL_DO_REPOSITORIO>
   cd BotDC2_git
   ```

2. Instale as dependências:
   ```bash
   pip install -r requirements.txt
   ```

3. Inicie o bot:
   ```bash
   python BotDC/main.py
   ```

---

## 📁 Estrutura do Projeto

```text
├── .env.example              # Modelo das variáveis de ambiente
├── docker-compose.yml        # Orquestração dos containers (bot + whisper Vulkan)
├── Dockerfile                # Imagem do bot (Python 3.11, FFmpeg, libopus)
├── Dockerfile.whisper        # Imagem do whisper.cpp compilado com Vulkan (Mesa RADV / CPU)
├── whisper-entrypoint.sh     # Auto-download do modelo GGML e detecção de GPU Vulkan
├── requirements.txt          # Dependências do projeto
├── readme.md                 # Documentação do projeto
└── BotDC/
    ├── main.py               # Ponto de entrada, eventos e comandos Slash
    ├── password_manager.py   # Servidor web do gerenciador de senhas (porta 8022)
    ├── ias.py                # Integração com APIs de IA para texto e chat
    ├── exs.py                # Desafios de programação e conselhos
    ├── exs.json              # Banco de questões de maratona locais
    ├── text_to_speech.py     # Conversão de texto para áudio (gTTS)
    ├── Models/
    │   ├── ConfessionManager.py  # Sistema de confissões anônimas via DM, /confissao e modal
    │   ├── VoiceManager.py       # Gerenciador unificado de voz + recepção DAVE (E2EE)
    │   ├── WhisperTranscriber.py # Motor local faster-whisper (GPU CUDA / fallback CPU)
    │   ├── VoiceTranscriber.py   # Sink por usuário, VAD/silêncio, loteamento e exportação
    │   ├── Dj.py                 # Gerenciamento de fila de música do YouTube
    │   ├── PlayList.py           # Estrutura de dados da playlist
    │   └── Embedders.py          # Estilização visual dos embeds e botões
    └── voices/                   # Efeitos sonoros e áudios temporários
```

---

## 📦 Principais Tecnologias
* [discord.py](https://discordpy.readthedocs.io/) + `discord-ext-voice-recv` + `davey` — Bot Discord com envio e recepção de voz compatível com DAVE E2EE.
* [whisper.cpp](https://github.com/ggml-org/whisper.cpp) (Vulkan / Mesa RADV) + [faster-whisper](https://github.com/SYSTRAN/faster-whisper) (CUDA / CPU) — Transcrição de voz local híbrida.
* [yt-dlp](https://github.com/yt-dlp/yt-dlp) — Extração e download de áudios do YouTube.
* [FFmpeg](https://ffmpeg.org/) — Processamento e streaming de áudio em tempo real.
* [gTTS](https://pypi.org/project/gTTS/) — Síntese de voz (Text-to-Speech).
* [httpx](https://www.python-httpx.org/) — Cliente HTTP assíncrono para consumo de APIs.
