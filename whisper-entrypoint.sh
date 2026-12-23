#!/usr/bin/env bash
set -euo pipefail

RAW_MODEL="${WHISPER_MODEL:-large-v3-turbo}"
# Aceita tanto "small" quanto "ggml-small.bin"
MODEL_NAME="${RAW_MODEL#ggml-}"
MODEL_NAME="${MODEL_NAME%.bin}"
MODEL_FILE="/models/ggml-${MODEL_NAME}.bin"
MODEL_URL="https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-${MODEL_NAME}.bin"

if [ ! -f "$MODEL_FILE" ] || [ ! -s "$MODEL_FILE" ]; then
    echo "📥 Baixando modelo GGML '${MODEL_NAME}' para ${MODEL_FILE}..."
    TMP_FILE="${MODEL_FILE}.tmp"
    rm -f "$TMP_FILE"
    curl -fL --retry 5 --retry-delay 3 --progress-bar -o "$TMP_FILE" "$MODEL_URL"
    mv "$TMP_FILE" "$MODEL_FILE"
    echo "✅ Modelo '${MODEL_NAME}' salvo em ${MODEL_FILE}"
else
    echo "✅ Modelo GGML já em cache: ${MODEL_FILE}"
fi

DEVICE_PREF="$(echo "${WHISPER_DEVICE:-auto}" | tr '[:upper:]' '[:lower:]')"
FLASH_ATTN="$(echo "${WHISPER_FLASH_ATTN:-false}" | tr '[:upper:]' '[:lower:]')"
CPU_THREADS="${WHISPER_CPU_THREADS:-6}"
BEAM_SIZE="${WHISPER_BEAM_SIZE:-5}"
PORT="${WHISPER_PORT:-8080}"

EXTRA_ARGS=()
USE_GPU="false"

if [ "$DEVICE_PREF" = "cpu" ]; then
    echo "💻 WHISPER_DEVICE=cpu definido — executando whisper-server apenas na CPU (${CPU_THREADS} threads)."
else
    VK_SUMMARY="$(vulkaninfo --summary 2>/dev/null || true)"
    if echo "$VK_SUMMARY" | grep -Eq "PHYSICAL_DEVICE_TYPE_DISCRETE_GPU|PHYSICAL_DEVICE_TYPE_INTEGRATED_GPU"; then
        USE_GPU="true"
        GPU_NAMES="$(echo "$VK_SUMMARY" | grep -E "deviceName" | sed 's/^[[:space:]]*//' | paste -sd ' | ' -)"
        echo "🚀 GPU Vulkan detectada: ${GPU_NAMES:-hardware GPU}"

        # Em GPUs AMD (ex.: RX 580 via Mesa RADV), restringe o ICD ao RADV para evitar interferência do llvmpipe
        if [ -z "${VK_DRIVER_FILES:-}" ] && [ -z "${VK_ICD_FILENAMES:-}" ]; then
            if echo "$VK_SUMMARY" | grep -Eqi "RADV|Radeon|AMD" && [ -f /usr/share/vulkan/icd.d/radeon_icd.x86_64.json ]; then
                export VK_DRIVER_FILES=/usr/share/vulkan/icd.d/radeon_icd.x86_64.json
                echo "🔧 Vulkan ICD fixado para Mesa RADV (${VK_DRIVER_FILES})"
            fi
        fi
    else
        echo "⚠️ Nenhuma GPU Vulkan física detectada em /dev/dri (somente CPU/llvmpipe) — usando CPU nativa (${CPU_THREADS} threads)."
    fi
fi

HELP_TEXT="$(whisper-server --help 2>&1 || true)"

# Habilita beam search (muito mais preciso que greedy em português informal)
if echo "$HELP_TEXT" | grep -q -- "--beam-size"; then
    EXTRA_ARGS+=("--beam-size" "$BEAM_SIZE")
elif echo "$HELP_TEXT" | grep -q -- " -bs "; then
    EXTRA_ARGS+=("-bs" "$BEAM_SIZE")
fi

if echo "$HELP_TEXT" | grep -q -- "--no-speech-thold"; then
    EXTRA_ARGS+=("--no-speech-thold" "0.6")
fi

if echo "$HELP_TEXT" | grep -q -- "--entropy-thold"; then
    EXTRA_ARGS+=("--entropy-thold" "2.4")
fi

if [ "$USE_GPU" = "false" ]; then
    EXTRA_ARGS+=("--no-gpu")
else
    # Em GPUs AMD Polaris (RX 580 2048SP, fp16=0), desabilitar Flash Attention garante estabilidade máxima no Vulkan
    if [ "$FLASH_ATTN" = "true" ]; then
        if echo "$HELP_TEXT" | grep -q -- "--flash-attn"; then
            EXTRA_ARGS+=("--flash-attn")
        fi
    else
        if echo "$HELP_TEXT" | grep -q -- "--no-flash-attn"; then
            EXTRA_ARGS+=("--no-flash-attn")
        fi
    fi
fi

echo "🎙️ Iniciando whisper-server (modelo=${MODEL_NAME}, gpu_vulkan=${USE_GPU}, beam=${BEAM_SIZE}, threads=${CPU_THREADS}, porta=${PORT})..."
exec whisper-server \
    -m "$MODEL_FILE" \
    --host 0.0.0.0 \
    --port "$PORT" \
    -t "$CPU_THREADS" \
    "${EXTRA_ARGS[@]}"
