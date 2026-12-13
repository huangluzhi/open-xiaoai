#!/bin/sh
# LX06 voice app. Standby audio requires an explicit opt-in on the paired PC.
set -u
umask 077
assets=/usr/share/lx06-live
instructions=/tmp/mico_aivs_lab/instruction.log
server="${LX06_SERVER:?Missing paired server}"
assistant=/etc/init.d/mico_aivs_lab
wake_interval=15

voice_call() {
    call_id=$1
    input_route=/audio/in
    if [ "$2" != default ]; then
        input_route="/audio/in?mode=$2"
    fi
    # Let the controller resume standby even if the audio directory cannot open.
    trap 'printf "call-done %s\n" "$call_id" >&3' EXIT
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
        printf 'call-done %s\n' "$call_id" >&3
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
    attempts=0
    while [ "$attempts" -lt 50 ]; do
        if grep -q '^HTTP/1.1 200 ' "$work/headers" 2>/dev/null; then
            break
        fi
        kill -0 "$download" 2>/dev/null || exit 1
        sleep 0.1
        attempts=$((attempts + 1))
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
        --header 'Expect:' --upload-file - "$server$input_route" < "$work/input" > /dev/null &
    upload=$!
    while kill -0 "$upload" 2>/dev/null && kill -0 "$download" 2>/dev/null; do
        sleep 0.1
    done
}

stop_child() {
    if [ -n "$1" ]; then
        kill "$1" 2>/dev/null || true
        wait "$1" 2>/dev/null || true
    fi
}

if [ -f "$assets/local-wake.sh" ]; then
    . "$assets/local-wake.sh"
fi

listen_for_wake() {
    wake_id=$1
    wake_input="$control/wake-input"
    wake_headers="$control/wake-headers"
    wake_reply="$control/wake-reply"
    task=
    mic=
    detector=
    kws_health=idle
    kws_cache="$control/kws"
    kws_input="$control/kws-input"
    kws_output="$control/kws-output"
    kws_response="$control/kws-response"
    kws_code="$control/kws-code"
    clean_wake() {
        trap - EXIT INT TERM
        stop_child "$task"
        stop_child "$detector"
        stop_child "$mic"
        rm -f "$wake_input" "$wake_headers" "$wake_reply" \
            "$kws_input" "$kws_output" "$kws_response" "$kws_code" "$kws_cache/.beat"
    }
    trap clean_wake EXIT
    trap 'exit 0' INT TERM
    mkfifo "$wake_input" || exit 1
    delay=$wake_interval
    if [ -f "$assets/local-wake.sh" ]; then
        delay=0
    fi
    while :; do
        if [ "$delay" -gt 0 ]; then
            sleep "$delay" &
            task=$!
            wait "$task"
            task=
        fi
        interval_start=$(date +%s)
        wake_pc=no
        if [ -f "$assets/local-wake.sh" ]; then
            kws_status "$kws_health"
            case "$kws_decision" in
                local-*)
                    kws_local
                    if [ -n "$kws_mode" ]; then
                        printf 'wake-hit %s %s\n' "$wake_id" "$kws_mode" >&3
                        exit 0
                    fi ;;
                pc) wake_pc=yes
                    case "$kws_health" in
                        low|failed) ;;
                        *) kws_health=pc ;;
                    esac ;;
                off) case "$kws_health" in low|failed) ;; *) kws_health=idle ;; esac ;;
            esac
        else
            : > "$wake_reply"
            : > "$wake_headers"
            curl -q --config "$assets/local.curl" --max-time 5 \
                --dump-header "$wake_headers" "$server/wake/enabled" > "$wake_reply" 2>/dev/null &
            task=$!
            wait "$task"
            enabled=$?
            task=
            if [ "$enabled" -eq 0 ] && grep -q '^HTTP/1.1 200 ' "$wake_headers" \
                && [ "$(cat "$wake_reply")" = on ]; then
                wake_pc=yes
            fi
        fi
        if [ "$wake_pc" = yes ]; then
            : > "$wake_reply"
            : > "$wake_headers"
            arecord -q -D noop -t raw -f S32_LE -r 16000 -c 1 -d "$wake_interval" \
                --buffer-size 1440 --period-size 360 > "$wake_input" &
            mic=$!
            curl -q --config "$assets/local.curl" --max-time 18 --header 'Expect:' \
                --dump-header "$wake_headers" --upload-file - "$server/wake/in" \
                < "$wake_input" > "$wake_reply" 2>/dev/null &
            task=$!
            # Some curl versions continue writing until stdin closes, even
            # after a successful early response. A complete mode tells us to
            # end standby capture before the active microphone session opens.
            while kill -0 "$task" 2>/dev/null; do
                if grep -q '^HTTP/1.1 200 ' "$wake_headers"; then
                    case "$(cat "$wake_reply")" in
                        live|text|audio|both|agent) stop_child "$mic"; mic=; break ;;
                    esac
                fi
                sleep 0.1
            done
            wait "$task"
            task=
            stop_child "$mic"
            mic=
            if grep -q '^HTTP/1.1 200 ' "$wake_headers"; then
                mode=$(cat "$wake_reply")
                case "$mode" in
                    live|text|audio|both|agent)
                        printf 'wake-hit %s %s\n' "$wake_id" "$mode" >&3
                        exit 0 ;;
                esac
            fi
        fi
        delay=$((wake_interval + interval_start - $(date +%s)))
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
boot=$!

# The listener watches the directory, including log replacement when the
# native service restarts. Only this controller starts microphone sessions.
control=$(mktemp -d /tmp/lx06-control.XXXXXX) || exit 1
mkfifo "$control/events" || exit 1
exec 3<> "$control/events"
"$assets/lx06-events" "$instructions" >&3 &
events=$!
session=
wake=
turn=0

cleanup() {
    trap - EXIT INT TERM
    stop_child "$session"
    stop_child "$wake"
    stop_child "$events"
    stop_child "$boot"
    exec 3>&-
    rm -f "$control/events"
    kws_cache="$control/kws"
    if [ -d "$kws_cache" ]; then
        kws_release_cache
    fi
    rmdir "$control"
}
trap cleanup EXIT
trap 'exit 0' INT TERM

resume_wake() {
    if [ -z "$wake" ]; then
        turn=$((turn + 1))
        listen_for_wake "$turn" &
        wake=$!
    fi
}

start_call() {
    stop_child "$wake"
    wake=
    turn=$((turn + 1))
    voice_call "$turn" "$1" &
    session=$!
}

resume_wake
while IFS= read -r event <&3; do
    case "$event" in
        "call-done $turn")
            wait "$session" 2>/dev/null || true
            session=
            resume_wake ;;
        "wake-hit $turn "*)
            mode=${event##* }
            case "$mode" in
                live|text|audio|both|agent)
                    if [ -n "$wake" ] && [ -z "$session" ]; then
                        # A hit already exits the listener. Sending TERM here
                        # can interrupt its EXIT cleanup and leave a stale FIFO.
                        wait "$wake" 2>/dev/null || true
                        wake=
                        start_call "$mode"
                    fi ;;
            esac ;;
        *RecognizeResult*双子对话*)
            printf '%s\n' "$event" | grep -Eq '"is_final"[[:space:]]*:[[:space:]]*true' || continue
            # Restart native output only for the two explicit original controls.
            if printf '%s\n' "$event" | grep -Eq '"text"[[:space:]]*:[[:space:]]*"结束双子对话(。|！)?"'; then
                "$assistant" restart >/dev/null 2>&1 &
                interrupt=$!
                stop_child "$wake"
                wake=
                stop_child "$session"
                session=
                wait "$interrupt" || true
                sleep 1
                resume_wake
            elif printf '%s\n' "$event" | grep -Eq '"text"[[:space:]]*:[[:space:]]*"开始双子对话(。|！)?"'; then
                "$assistant" restart >/dev/null 2>&1
                if [ -z "$session" ]; then
                    stop_child "$wake"
                    wake=
                    sleep 1
                    start_call default
                fi
            fi ;;
    esac
done
