# Sourced by voice-session.sh. Microphone data stays inside the private
# control directory unless the paired PC explicitly selects its old mode.
kws_ram_min=180224
kws_available_first=90112
kws_available_cached=53248
kws_available_running=12288
kws_tmp_min=40960
kws_tmp_reserve=8192
kws_refresh=15
kws_start_timeout=18
kws_beat_timeout=10

kws_hash() {
    [ "${#1}" -eq 64 ] && case "$1" in *[!0-9a-f]*) false ;; *) true ;; esac
}

kws_fetch() {
    curl -q --config "$assets/local.curl" --max-time "$3" \
        --output "$2" --write-out '%{http_code}' "$server$1" > "$kws_code" 2>/dev/null &
    task=$!
    wait "$task"
    kws_request_status=$?
    task=
    [ "$kws_request_status" -eq 0 ] && [ "$(cat "$kws_code")" = 200 ]
}

kws_resources() {
    set -- $(awk '/^MemTotal:/{total=$2} /^MemAvailable:/{avail=$2}
                   END{printf "%d %d",total,avail}' /proc/meminfo)
    kws_ram=${1:-0}
    kws_available=${2:-0}
    kws_data=$(df -Pk /data 2>/dev/null | awk 'NR>1 && $4 ~ /^[0-9]+$/ {print $4; exit}')
    kws_data=${kws_data:-0}
    kws_tmp=$(df -Pk "$control" 2>/dev/null | awk 'NR>1 && $4 ~ /^[0-9]+$/ {print $4; exit}')
    kws_tmp=${kws_tmp:-0}
}

kws_status() {
    kws_resources
    kws_decision=off
    if kws_fetch "/kws/status?ram=$kws_ram&avail=$kws_available&data=$kws_data&state=$1" "$kws_response" 5; then
        kws_value=$(cat "$kws_response")
        case "$kws_value" in
            off|pc) kws_decision=$kws_value ;;
            local-*)
                kws_hash "${kws_value#local-}" && kws_decision=$kws_value ;;
        esac
    fi
}

kws_assets() {
    [ -f "$assets/kws-manifest" ] || return 1
    mkdir -p "$kws_cache" || return 1
    while IFS=' ' read -r kws_checksum kws_name kws_extra; do
        kws_hash "$kws_checksum" && [ -z "$kws_extra" ] || return 1
        case "$kws_name" in
            ''|.*|-*|*[!a-zA-Z0-9._+-]*) return 1 ;;
        esac
        if [ -f "$kws_cache/$kws_name" ] &&
            printf '%s  %s\n' "$kws_checksum" "$kws_name" | (cd "$kws_cache" && sha256sum -c -) >/dev/null 2>&1
        then
            continue
        fi
        kws_download_resources || return 1
        kws_fetch "/kws/asset/$kws_name" "$kws_cache/.asset" 12 || return 1
        kws_download_resources || return 1
        [ "$(sha256sum "$kws_cache/.asset" | cut -d' ' -f1)" = "$kws_checksum" ] || return 1
        mv -f "$kws_cache/.asset" "$kws_cache/$kws_name" || return 1
    done < "$assets/kws-manifest"
    chmod 700 "$kws_cache/ld-linux-armhf.so.3" "$kws_cache/lx06-kws" &&
        : > "$kws_cache/.ready"
}

kws_download_resources() {
    kws_resources
    if [ "$kws_available" -lt "$kws_available_cached" ] || [ "$kws_tmp" -lt "$kws_tmp_reserve" ]; then
        kws_health=low
        return 1
    fi
}

kws_words() {
    if [ -f "$kws_cache/words.txt" ] &&
        [ "$(sha256sum "$kws_cache/words.txt" | cut -d' ' -f1)" = "$kws_expected" ]
    then
        return 0
    fi
    kws_download_resources || return 1
    kws_fetch "/kws/words/$kws_expected" "$kws_cache/.words" 6 || return 1
    [ "$(sha256sum "$kws_cache/.words" | cut -d' ' -f1)" = "$kws_expected" ] || return 1
    mv -f "$kws_cache/.words" "$kws_cache/words.txt"
}

kws_stop_capture() {
    stop_child "$detector"
    detector=
    stop_child "$mic"
    mic=
    rm -f "$kws_input" "$kws_output" "$kws_cache/.beat"
}

kws_release_cache() {
    if [ -d "$kws_cache" ]; then
        rm -f "$kws_cache/"* "$kws_cache/.asset" "$kws_cache/.words" \
            "$kws_cache/.ready" "$kws_cache/.beat"
        rmdir "$kws_cache"
    fi
}

kws_uptime() {
    read -r kws_now kws_unused < /proc/uptime
    kws_now=${kws_now%%.*}
}

kws_read_beat() {
    kws_beat=
    if [ -f "$kws_cache/.beat" ]; then
        read -r kws_beat < "$kws_cache/.beat"
    fi
    case "$kws_beat" in ''|*[!0-9]*) return 1 ;; esac
}

kws_fail_capture() {
    kws_stop_capture
    kws_release_cache
    kws_health=$1
}

# Sets kws_mode only after a successful acknowledgement from the paired PC.
kws_local() {
    kws_mode=
    kws_expected=${kws_decision#local-}
    kws_available_min=$kws_available_first
    if [ -f "$kws_cache/.ready" ]; then
        kws_available_min=$kws_available_cached
    elif [ "$kws_tmp" -lt "$kws_tmp_min" ]; then
        kws_fail_capture low
        return
    fi
    if [ "$kws_ram" -lt "$kws_ram_min" ] || [ "$kws_available" -lt "$kws_available_min" ]; then
        kws_fail_capture low
        return
    fi
    kws_health=loading
    if ! kws_assets || ! kws_words; then
        case "$kws_health" in low) kws_fail_capture low ;; *) kws_fail_capture failed ;; esac
        return
    fi
    kws_status loading
    [ "$kws_decision" = "local-$kws_expected" ] || return

    if ! rm -f "$kws_cache/.beat" || ! mkfifo "$kws_input"; then
        kws_fail_capture failed
        return
    fi
    arecord -q -D noop -t raw -f S32_LE -r 16000 -c 1 \
        --buffer-size 1440 --period-size 360 > "$kws_input" &
    mic=$!
    (
        cd "$kws_cache" || exit 1
        exec ./ld-linux-armhf.so.3 --library-path . ./lx06-kws words.txt
    ) < "$kws_input" > "$kws_output" 2>/dev/null &
    detector=$!
    kws_uptime
    kws_deadline=$((kws_now + kws_start_timeout))
    kws_check=$((kws_now + kws_refresh))
    kws_last_beat=
    while kill -0 "$detector" 2>/dev/null; do
        kws_uptime
        if kws_read_beat && [ "$kws_last_beat" != "$kws_beat" ]; then
            if [ -z "$kws_last_beat" ]; then
                kws_health=local
                kws_check=$kws_now
            fi
            kws_last_beat=$kws_beat
            kws_deadline=$((kws_now + kws_beat_timeout))
        elif [ "$kws_now" -ge "$kws_deadline" ]; then
            kws_fail_capture failed
            return
        fi
        if [ "$kws_now" -ge "$kws_check" ]; then
            kws_status "$kws_health"
            if [ "$kws_available" -lt "$kws_available_running" ]; then
                kws_fail_capture low
                return
            fi
            if [ "$kws_decision" != "local-$kws_expected" ]; then
                kws_stop_capture
                kws_health=idle
                return
            fi
            kws_check=$((kws_now + kws_refresh))
        fi
        sleep 1
    done
    wait "$detector"
    kws_exit=$?
    detector=
    kws_candidate=$(cat "$kws_output")
    if ! kws_read_beat; then
        kws_fail_capture failed
        return
    fi
    kws_stop_capture
    kws_health=idle
    case "$kws_exit:$kws_candidate" in
        0:live|0:text|0:audio|0:both|0:agent)
            if kws_fetch "/kws/hit/$kws_expected/$kws_candidate" "$kws_response" 5 &&
                [ "$(cat "$kws_response")" = ok ]; then
                kws_mode=$kws_candidate
            fi ;;
        *) kws_fail_capture failed ;;
    esac
}
