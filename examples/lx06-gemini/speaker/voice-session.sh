#!/bin/sh
# LX06 voice app. Only an explicit, final local speech command starts a call.
# The PC receives live audio only between the start and end tones.
set -u
umask 077
assets=/usr/share/lx06-live
instructions=/tmp/mico_aivs_lab/instruction.log
server="${LX06_SERVER:?Missing paired server}"
assistant=/etc/init.d/mico_aivs_lab

voice_call() {
    work=$(mktemp -d /tmp/lx06-call.XXXXXX) || exit 1
    playback=
    download=
    capture=
    upload=
    announced=no
    finish() {
        trap - EXIT INT TERM
        for child in "$capture" "$upload" "$download" "$playback"; do
            if [ -n "$child" ]; then
                kill "$child" 2>/dev/null || true
                wait "$child" 2>/dev/null || true
            fi
        done
        rm -f "$work/sound" "$work/input" "$work/headers"
        rmdir "$work"
        if [ "$announced" = yes ]; then
            aplay -q "$assets/close.wav"
        fi
    }
    trap finish EXIT
    trap 'exit 0' INT TERM
    mkfifo "$work/sound" "$work/input" || exit 1
    # Only the pinned local computer has a server certificate for this pair.
    aplay -q -t raw -f S16_LE -r 24000 -c 1 --buffer-size 1440 --period-size 360 \
        - < "$work/sound" &
    playback=$!
    curl -q --config "$assets/local.curl" --max-time 100 \
        --dump-header "$work/headers" "$server/audio/out" > "$work/sound" &
    download=$!
    for second in 1 2 3 4 5; do
        if grep -q '^HTTP/1.1 200 ' "$work/headers" 2>/dev/null; then
            break
        fi
        kill -0 "$download" 2>/dev/null || exit 1
        sleep 1
    done
    grep -q '^HTTP/1.1 200 ' "$work/headers" || exit 1
    aplay -q "$assets/open.wav" || exit 1
    announced=yes
    # The actual LX06 uses the shared A113 capture device. ALSA's plug
    # converts the hardware sample rate to the mono Gemini input rate.
    arecord -q -D noop -t raw -f S32_LE -r 16000 -c 1 -d 90 \
        --buffer-size 1440 --period-size 360 > "$work/input" &
    capture=$!
    curl -q --config "$assets/local.curl" --max-time 93 \
        --header 'Expect:' --upload-file - "$server/audio/in" < "$work/input" > /dev/null &
    upload=$!
    while kill -0 "$upload" 2>/dev/null && kill -0 "$download" 2>/dev/null; do
        sleep 0.1
    done
}

# One boot signal after Wi-Fi and the factory voice service have had time
# to start. No audio, transcripts or device identifiers accompany it.
(
    sleep 45
    status=waiting
    if [ -f "$instructions" ]; then
        status=ready
    fi
    curl -q --config "$assets/local.curl" --max-time 8 "$server/boot/$status" > /dev/null
) &

# The listener watches the directory, including log replacement when the
# native service restarts. The pipe stays local to the speaker.
"$assets/lx06-events" "$instructions" | (
    session=
    stop_call() {
        if [ -n "$session" ]; then
            kill "$session" 2>/dev/null || true
            wait "$session" 2>/dev/null || true
            session=
        fi
    }
    trap stop_call EXIT

    while IFS= read -r event; do
        case "$event" in
            *RecognizeResult*双子对话*) ;;
            *) continue ;;
        esac
        printf '%s\n' "$event" | grep -Eq '"is_final"[[:space:]]*:[[:space:]]*true' || continue
        if printf '%s\n' "$event" | grep -Eq '"text"[[:space:]]*:[[:space:]]*"结束双子对话(。|！)?"'; then
            action=stop
        elif printf '%s\n' "$event" | grep -Eq '"text"[[:space:]]*:[[:space:]]*"开始双子对话(。|！)?"'; then
            action=start
        else
            continue
        fi
        # Match the upstream XiaoZhi/MiGPT interrupt, restricted to the two
        # local controls. Do not mute the speaker or pause unrelated media.
        if [ "$action" = stop ]; then
            "$assistant" restart >/dev/null 2>&1 &
            interrupt=$!
            stop_call
            wait "$interrupt" || true
            sleep 1
        else
            "$assistant" restart >/dev/null 2>&1
            if [ -z "$session" ] || ! kill -0 "$session" 2>/dev/null; then
                sleep 1
                voice_call &
                session=$!
            fi
        fi
    done
)
