#!/usr/bin/env bash
#
# Description: Auto test download & I/O speed & network speed script
#
# Copyright (C) 2015 - 2026 Teddysun <i@teddysun.com>
# Thanks: LookBack <admin@dwhd.org>
# URL: https://teddysun.com/444.html
# https://github.com/teddysun/across/blob/master/bench.sh

export LC_ALL=C

speed_test() {
    local server_id="$1" node="$2" result
    local args=(--format=json --accept-license --accept-gdpr)
    if [[ -n "$server_id" ]]; then
        args+=(--server-id="$server_id")
    fi
    if ! result=$(./speedtest-cli/speedtest "${args[@]}"); then
        result='{}'
    fi
    printf '%s\t%s\n' "$node" "$result"
}

speed() {
    speed_test '' 'Speedtest.net'
    speed_test '7190'  'Los Angeles, US'
    speed_test '22288' 'Dallas, US'
    speed_test '64420' 'Montreal, CA'
    speed_test '61933' 'Paris, FR'
    speed_test '41423' 'Amsterdam, NL'
    speed_test '5396'  'Suzhou, CN'
    speed_test '59387' 'Ningbo, CN'
    speed_test '32155' 'Hong Kong, CN'
    speed_test '13623' 'Singapore, SG'
    speed_test '65092' 'Taipei, CN'
    speed_test '48463' 'Tokyo, JP'
}

install_speedtest() {

    if [[ -e "./speedtest-cli/speedtest" ]]; then
        return 0
    fi

    sys_bit=""
    local sysarch
    sysarch="$(uname -m)"

    if [[ "${sysarch}" = "unknown" ]] || [[ -z "${sysarch}" ]]; then
        sysarch="$(arch)"
    fi

    case "${sysarch}" in
        x86_64|amd64)
            sys_bit="x86_64"
            ;;
        i386|i686)
            sys_bit="i386"
            ;;
        armv8|armv8l|aarch64|arm64)
            sys_bit="aarch64"
            ;;
        armv7|armv7l)
            sys_bit="armhf"
            ;;
        armv6|armv6l)
            sys_bit="armel"
            ;;
        *)
            echo "Error: Unsupported system architecture (${sysarch}).\n"
            exit 1
            ;;
    esac

    local url1 url2
    # https://www.speedtest.net/apps/cli
    url1="https://install.speedtest.net/app/cli/ookla-speedtest-1.2.0-linux-${sys_bit}.tgz"
    url2="https://dl.lamp.sh/files/ookla-speedtest-1.2.0-linux-${sys_bit}.tgz"
    if ! wget -q -T10 -O speedtest.tgz "${url1}"; then
        if ! wget -q -T10 -O speedtest.tgz "${url2}"; then
            echo "Error: Failed to download speedtest-cli.\n"
            exit 1
        fi
    fi

    mkdir -p speedtest-cli && tar zxf speedtest.tgz -C ./speedtest-cli && chmod +x ./speedtest-cli/speedtest
    rm -f speedtest.tgz

}

install_speedtest && speed
