#!/usr/bin/env bash
# VPN Bot Lite — установка и обслуживание.
#   ./vpn.sh install [BOT_TOKEN] [ADMIN_ID]   установка (Docker, настройки ядра, автообновление)
#   ./vpn.sh update                           обновить бота из git и пересобрать
#   ./vpn.sh rollback                         вернуть версию, которая была до последнего обновления
#   ./vpn.sh https [ПОРТ]                     подписки по https (бесплатный адрес IP.nip.io + Let's Encrypt; ПОРТ — публичный, например текущий 2097)
#   ./vpn.sh ddns ИМЯ ТОКЕН [IP]              свой адрес ИМЯ.duckdns.org вместо IP — при смене IP устройства менять не нужно
#   ./vpn.sh stealth [off]                    максимальная маскировка: VLESS на 443/8443, SNI = свой домен, сайт-приманка
#   ./vpn.sh https-cert CERT KEY              подписки по https с готовым сертификатом
#   ./vpn.sh cleanup                          освободить место: старые образы Docker, журнал, кэш apt, старые логи
#   ./vpn.sh doctor                           вся диагностика одним выводом (без секретов) — пришлите его целиком
#   ./vpn.sh restart | stop | status | logs
# Только AmneziaWG, без VLESS/XHTTP: VLESS=0 в .env и ./vpn.sh restart (вернуть — удалить строку и restart)
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR"
UNIT=vpnbot-lite-update

log() { printf '\033[1;32m==>\033[0m %s\n' "$*"; }
die() { printf '\033[1;31mОшибка:\033[0m %s\n' "$*" >&2; exit 1; }
need_root() { [ "$(id -u)" -eq 0 ] || die "запустите от root (sudo $0 $*)"; }
env_get() { grep -E "^$1=" .env 2>/dev/null | tail -1 | cut -d= -f2- || true; }
env_port() { local v; v="$(env_get "$1")"; echo "${v:-$2}"; }  # env_port VAR default
env_del() { sed -i "/^$1=/d" .env; }
env_set() {
    if grep -qE "^$1=" .env; then sed -i "s|^$1=.*|$1=$2|" .env; else echo "$1=$2" >> .env; fi
}
ask() {  # ask VAR "prompt" — читает из терминала, даже если скрипт запущен через pipe
    local value=""
    while [ -z "$value" ]; do read -r -p "$2: " value < /dev/tty; done
    env_set "$1" "$value"
}

install_docker() {
    if command -v docker >/dev/null && docker compose version >/dev/null 2>&1; then return; fi
    log "Устанавливаю Docker"
    curl -fsSL https://get.docker.com | sh
    systemctl enable --now docker
}

tune_kernel() {
    log "Включаю BBR, форвардинг (AmneziaWG) и увеличиваю UDP-буферы (AmneziaWG)"
    cat > /etc/sysctl.d/99-vpnbot-lite.conf <<'EOF'
net.ipv4.ip_forward=1
net.core.default_qdisc=fq
net.ipv4.tcp_congestion_control=bbr
net.core.rmem_max=16777216
net.core.wmem_max=16777216
net.ipv4.tcp_fastopen=3
EOF
    sysctl --system >/dev/null || true
}

open_firewall() {
    command -v ufw >/dev/null && ufw status | grep -q "Status: active" || return 0
    log "Открываю порты в ufw"
    if [ "$(env_get VLESS)" = 0 ]; then   # AmneziaWG only: no VPN ports over TCP, 443 only for the notes site
        [ "$(env_port XHTTP_PORT 8443)" = 0 ] || ufw delete allow "$(env_port XHTTP_PORT 8443)/tcp" >/dev/null 2>&1 || true
        if [ "$(env_get DECOY_BIND)" = 0.0.0.0 ]; then
            ufw allow "$(env_port DECOY_PORT 443)/tcp"
        else
            ufw delete allow "$(env_port XRAY_PORT 443)/tcp" >/dev/null 2>&1 || true
        fi
    else
        ufw allow "$(env_port XRAY_PORT 443)/tcp"
        [ "$(env_port XHTTP_PORT 8443)" = 0 ] || ufw allow "$(env_port XHTTP_PORT 8443)/tcp"
    fi
    ufw allow "$(env_port AWG_PORT 51820)/udp"
    ufw allow "$(env_port SUB_PORT 2096)/tcp"
}

sync_vless() {
    # VLESS=0 (AmneziaWG only): the bot does not start Xray, so the notes site moves from 127.0.0.1:9443 (behind
    # REALITY) to the public 443, served by Caddy itself. VLESS back on — the site goes back behind REALITY.
    if [ "$(env_get VLESS)" = 0 ]; then
        if [ "$(env_get COMPOSE_PROFILES)" = https ] && [ -n "$(env_get SUB_DOMAIN)" ] \
            && [ "$(env_get DECOY_BIND)" != 0.0.0.0 ]; then
            env_set VLESS_OLD_DECOY_PORT "$(env_port DECOY_PORT 9443)"
            env_set DECOY_PORT 443
            env_set DECOY_BIND 0.0.0.0
            log "VLESS выключен: сайт будет открываться на 443 напрямую через Caddy"
        fi
    elif [ "$(env_get DECOY_BIND)" = 0.0.0.0 ]; then
        env_set DECOY_PORT "$(env_port VLESS_OLD_DECOY_PORT 9443)"
        env_del DECOY_BIND
        env_del VLESS_OLD_DECOY_PORT
        log "VLESS снова включён: сайт возвращается за REALITY"
    fi
}

cmd_restart() {
    sync_vless
    [ "$(id -u)" -ne 0 ] || open_firewall
    docker compose up -d --force-recreate
}

version_url() {  # raw-ссылка на VERSION в GitHub, чтобы бот видел новые версии
    local remote branch prefix slug
    remote="$(git remote get-url origin 2>/dev/null || true)"
    [[ "$remote" == *github.com* ]] || return 0
    branch="$(git rev-parse --abbrev-ref HEAD)"
    prefix="$(git rev-parse --show-prefix)"
    slug="$(echo "$remote" | sed -E 's#^(git@github.com:|https://github.com/)##; s#\.git$##')"
    echo "https://raw.githubusercontent.com/$slug/$branch/${prefix}VERSION"
}

install_update_unit() {
    log "Включаю обновление бота по кнопке в Telegram"
    cat > /etc/systemd/system/$UNIT.path <<EOF
[Unit]
Description=VPN Bot Lite: update requested from Telegram

[Path]
PathExists=$DIR/data/update.request

[Install]
WantedBy=multi-user.target
EOF
    cat > /etc/systemd/system/$UNIT.service <<EOF
[Unit]
Description=VPN Bot Lite: update

[Service]
Type=oneshot
ExecStart=$DIR/vpn.sh update
EOF
    systemctl daemon-reload
    systemctl enable --now $UNIT.path
}

check_ports() {
    local port
    for port in "$(env_port XRAY_PORT 443)" "$(env_port XHTTP_PORT 8443)" "$(env_port SUB_PORT 2096)"; do
        [ "$port" = 0 ] && continue
        if ss -ltnH "sport = :$port" 2>/dev/null | grep -q . && ! docker ps --format '{{.Names}}' | grep -q '^vpnbot-lite$'; then
            echo "⚠️  Порт $port/tcp уже занят другим процессом:"; ss -ltnpH "sport = :$port" || true
            echo "   Освободите его или поменяйте порт в .env"
        fi
    done
}

cmd_install() {
    need_root "$@"
    [ -f .env ] || cp .env.example .env
    [ -n "$(env_get AWG_PORT)" ] || env_set AWG_PORT 51820  # .env от версии без AmneziaWG
    [ -n "${1:-}" ] && env_set BOT_TOKEN "$1"
    [ -n "${2:-}" ] && env_set ADMIN_IDS "$2"
    [ -n "$(env_get BOT_TOKEN)" ] || ask BOT_TOKEN "Токен бота от @BotFather"
    [ -n "$(env_get ADMIN_IDS)" ] || ask ADMIN_IDS "Ваш Telegram ID (узнать: @userinfobot)"
    # always from this checkout: a .env carried over from another repository or branch must follow it
    [ -z "$(version_url)" ] || env_set BOT_VERSION_URL "$(version_url)"
    mkdir -p data
    install_docker
    tune_kernel
    open_firewall
    check_ports
    install_update_unit
    [ -z "$(image_ref)" ] || env_set VPNBOT_IMAGE "$(image_ref)"
    get_image   # готовый образ с GitHub; если его нет — сборка на сервере
    docker compose up -d
    log "Готово! Откройте бота в Telegram и нажмите /start"
}

cmd_https() {
    need_root "$@"
    local ip domain port url old_url
    old_url="$(env_get SUB_URL)"
    ip="$(env_get SERVER_HOST)"
    if [ -n "$ip" ] && ! [[ "$ip" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
        domain="$ip"  # SERVER_HOST — уже домен (например, DuckDNS)
    else
        [[ "$ip" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]] || ip="$(curl -4 -fsS --max-time 10 https://api.ipify.org)"
        domain="$(echo "$ip" | tr . -).nip.io"  # бесплатное имя, которое указывает на этот IP
    fi
    port="${1:-$(env_port SUB_HTTPS_PORT 2443)}"
    url="https://$domain"
    [ "$port" = 443 ] || url="$url:$port"
    if ss -ltnH "sport = :80" 2>/dev/null | grep -q . && ! docker ps --format '{{.Names}}' | grep -q '^vpnbot-lite-caddy$'; then
        echo "⚠️  Порт 80 занят — Let's Encrypt проверяет адрес через него, сертификат не выпустится:"
        ss -ltnpH "sport = :80" || true
        die "освободите порт 80 (например, остановите старый vpnbot: cd /root/vpnbot && make d) и повторите"
    fi
    # Caddy takes the public port; the bot's subscription server moves behind it (plain http on localhost).
    # Keeping the public port keeps every subscription link the apps already have.
    if [ "$port" = "$(env_port SUB_PORT 2096)" ]; then
        if [ "$port" = 2096 ]; then env_set SUB_PORT 2095; else env_set SUB_PORT 2096; fi
    fi
    env_set SUB_LISTEN 127.0.0.1
    env_del SUB_CERT
    env_del SUB_KEY
    env_del SUB_CERT_DIR
    env_set SUB_DOMAIN "$domain"
    env_set SUB_HTTPS_PORT "$port"
    env_set SUB_URL "$url"
    env_set COMPOSE_PROFILES https
    if command -v ufw >/dev/null && ufw status | grep -q "Status: active"; then
        ufw allow 80/tcp
        ufw allow "$port/tcp"
    fi
    log "Включаю HTTPS для подписок: $url"
    docker compose up -d --force-recreate
    log "Получаю сертификат (до 2 минут)…"
    for _ in $(seq 24); do
        if curl -fsS --max-time 5 "$url/health" >/dev/null 2>&1; then
            log "Готово! Подписки открываются по $url/sub/… (сертификат Let's Encrypt, продлевается сам)"
            if [ "$url" != "$old_url" ]; then log "Адрес подписок изменился — новые ссылки в боте: Пользователи → Ключи и QR"; fi
            return
        fi
        sleep 5
    done
    echo "Сертификат пока не получен. Проверьте, открыт ли порт 80 у хостера, и посмотрите логи:"
    echo "  docker compose logs caddy --tail 30"
}

cmd_ddns() {
    need_root "$@"
    [ $# -ge 2 ] || die "использование: ./vpn.sh ddns ИМЯ ТОКЕН [IP] (имя и токен — на duckdns.org; IP — если у сервера их несколько)"
    local name="${1%.duckdns.org}" token="$2" ip="${3:-}" answer domain
    domain="$name.duckdns.org"
    if [ -n "$ip" ]; then
        hostname -I | tr ' ' '\n' | grep -qx "$ip" || die "IP $ip не найден на этом сервере (hostname -I: $(hostname -I))"
        env_set DDNS_IP "$ip"   # клиентам — этот адрес, даже если сервер выходит в интернет с другого
    else
        env_del DDNS_IP
        ip="$(curl -4 -fsS --max-time 10 https://api.ipify.org)" || die "не удалось узнать внешний IP"
    fi
    answer="$(curl -fsS --max-time 15 "https://www.duckdns.org/update?domains=$name&token=$token&ip=$ip" || true)"
    [ "$answer" = OK ] || die "DuckDNS ответил «${answer:-нет ответа}» — проверьте имя и токен на duckdns.org"
    log "$domain → $ip"
    env_set DDNS_DOMAIN "$domain"
    env_set DDNS_TOKEN "$token"
    env_set SERVER_HOST "$domain"
    chmod 600 .env
    log "Жду, пока имя начнёт открываться (до 2 минут)…"
    for _ in $(seq 24); do
        getent ahostsv4 "$domain" | grep -q "^$ip " && break
        sleep 5
    done
    cmd_https "$(env_port SUB_HTTPS_PORT 2443)"   # https-подписки с сертификатом на это имя и перезапуск
    cat <<EOF

Готово. Теперь устройства подключаются к $domain, а бот сам обновляет DuckDNS при смене IP.
Один раз поменяйте адрес на устройствах:
  • Happ — удалите подписку и добавьте новую из бота (Пользователи → Ключи и QR)
  • роутер — «Адрес и порт пира»: $domain:$(env_port AWG_PORT 51820)
  • AmneziaWG на телефонах и ПК — новый .conf из бота
EOF
}

cmd_stealth() {
    need_root "$@"
    local domain port
    [ "$(env_get VLESS)" != 0 ] || die "VLESS выключен (VLESS=0 в .env): маскировка нужна только для VLESS"
    if [ "${1:-}" = off ]; then
        env_set SELF_SNI 0
        env_set XRAY_PORT "$(env_port STEALTH_OLD_XRAY_PORT 443)"
        env_set XHTTP_PORT "$(env_port STEALTH_OLD_XHTTP_PORT 8443)"
        docker compose up -d --force-recreate
        log "Маскировка под свой сайт выключена, порты: $(env_get XRAY_PORT) и $(env_get XHTTP_PORT). В Happ нажмите 🔄 у подписки."
        return
    fi
    domain="$(env_get SERVER_HOST)"
    if [ -z "$domain" ] || [[ "$domain" =~ ^[0-9.]+$ ]] || [ "$(env_get COMPOSE_PROFILES)" != https ]; then
        die "нужен свой домен с сертификатом: сначала ./vpn.sh ddns ИМЯ ТОКЕН"
    fi
    for port in 443 8443 "$(env_port DECOY_PORT 9443)"; do
        # xray (VPN) and caddy (the decoy site) are ours; anything else would clash
        if ss -ltnpH "sport = :$port" 2>/dev/null | grep -v -e '"xray"' -e '"caddy"' | grep -q .; then
            ss -ltnpH "sport = :$port"
            die "порт $port занят другой программой"
        fi
    done
    if [ "$(env_get SELF_SNI)" != 1 ]; then
        env_set STEALTH_OLD_XRAY_PORT "$(env_port XRAY_PORT 443)"
        env_set STEALTH_OLD_XHTTP_PORT "$(env_port XHTTP_PORT 8443)"
    fi
    env_set XRAY_PORT 443
    env_set XHTTP_PORT 8443
    env_set SELF_SNI 1
    env_set DECOY_PORT "$(env_port DECOY_PORT 9443)"
    if command -v ufw >/dev/null && ufw status | grep -q "Status: active"; then
        ufw allow 443/tcp
        ufw allow 8443/tcp
    fi
    docker compose up -d --force-recreate
    log "Проверяю: посторонний посетитель https://$domain/ должен увидеть сайт (до 2 минут)…"
    for _ in $(seq 24); do
        if curl -fsS --max-time 5 --resolve "$domain:443:127.0.0.1" "https://$domain/" 2>/dev/null | grep -q "<title>"; then
            cat <<EOF

Готово. На 443 и 8443 теперь «обычный сайт» $domain с настоящим сертификатом,
VPN-клиенты подключаются внутри него с SNI = $domain.
  • Happ — нажмите 🔄 у подписки (порты и SNI поменялись)
  • роутер и AmneziaWG — ничего не менять
Откатить: ./vpn.sh stealth off
EOF
            return
        fi
        sleep 5
    done
    echo "Сайт пока не отвечает через 443. Логи: docker compose logs caddy --tail 30; ./vpn.sh doctor"
}

cmd_https_cert() {
    need_root "$@"
    local cert="${1:-}" key="${2:-}" domain url port
    [ -f "$cert" ] && [ -f "$key" ] || die "укажите файлы сертификата и ключа: ./vpn.sh https-cert CERT KEY"
    [ "$(dirname "$cert")" = "$(dirname "$key")" ] || die "сертификат и ключ должны лежать в одной папке"
    domain="$(openssl x509 -in "$cert" -noout -ext subjectAltName 2>/dev/null | grep -o 'DNS:[^,]*' | head -1 | cut -d: -f2)"
    [ -n "$domain" ] || die "в сертификате нет доменного имени"
    openssl x509 -in "$cert" -noout -checkend 0 >/dev/null || die "сертификат просрочен"
    port="$(env_port SUB_PORT 2096)"
    url="https://$domain"
    [ "$port" = 443 ] || url="$url:$port"
    env_set SUB_CERT_DIR "$(cd "$(dirname "$cert")" && pwd)"
    env_set SUB_CERT "/certs/$(basename "$cert")"
    env_set SUB_KEY "/certs/$(basename "$key")"
    env_set SUB_URL "$url"
    log "Подписки будут по $url (сертификат $(openssl x509 -in "$cert" -noout -enddate | cut -d= -f2))"
    docker compose up -d --force-recreate vpnbot
    for _ in $(seq 12); do
        if curl -fsS --max-time 5 --resolve "$domain:$port:127.0.0.1" "$url/health" >/dev/null 2>&1; then
            log "Готово! Новые ссылки — в боте: Пользователи → пользователь → Ключи и QR"
            return
        fi
        sleep 5
    done
    echo "Не отвечает по https. Логи: ./vpn.sh logs"
}

cmd_import_awg() {
    need_root "$@"
    local src="${1:-}" mode="${2:-}" old=/root/vpnbot/config conf clients out port subnet
    case "$src" in
        wg0) conf="$old/wg0.conf"; clients="$old/clients.json" ;;
        wg1) conf="$old/wg1.conf"; clients="$old/clients1.json" ;;
        *) die "укажите, что переносить: ./vpn.sh import-awg wg0 (порт 51820) или wg1 (порт 51821)" ;;
    esac
    [ -s "$conf" ] || die "не найден $conf"
    mkdir -p data/import
    cp "$conf" data/import/server.conf
    if [ -s "$clients" ]; then cp "$clients" data/import/clients.json; else rm -f data/import/clients.json; fi
    trap 'rm -rf "$DIR/data/import"' EXIT  # keys must not stay lying around

    log "Читаю $conf"
    out="$(docker compose run --rm --no-deps -T --name vpnbot-lite-import vpnbot python -m app.import_awg \
        /data/import/server.conf /data/import/clients.json)" || { echo "$out"; die "не удалось прочитать конфиг"; }
    echo "$out" | grep -v '^ENV '
    port="$(echo "$out" | sed -n 's/^ENV AWG_PORT=//p')"
    subnet="$(echo "$out" | sed -n 's/^ENV AWG_SUBNET=//p')"
    if [ "$mode" != "--apply" ]; then
        echo
        echo "Это проверка, ничего не изменено. Чтобы перенести: ./vpn.sh import-awg $src --apply"
        return
    fi

    if ss -lunpH "sport = :$port" 2>/dev/null | grep -v amneziawg | grep -q .; then
        ss -lunpH "sport = :$port"
        die "порт $port/udp занят (старый бот ещё работает?) — остановите его: cd /root/vpnbot && make d"
    fi
    log "Переношу (бот перезапустится)"
    env_set AWG_PORT "$port"
    env_set AWG_SUBNET "$subnet"
    docker compose stop vpnbot
    docker compose run --rm --no-deps -T --name vpnbot-lite-import vpnbot python -m app.import_awg \
        /data/import/server.conf /data/import/clients.json --apply | grep -v '^ENV '
    docker compose up -d vpnbot
    if command -v ufw >/dev/null && ufw status | grep -q "Status: active"; then ufw allow "$port/udp"; fi
    log "Готово: AmneziaWG на порту $port/udp. Роутеры и телефоны со старыми конфигами переподключатся сами."
}

cmd_doctor() {
    # everything usually asked for when something breaks; secrets are masked
    local mask='s/(secret=|PrivateKey *= *|PresharedKey *= *|password[=:] *|BOT_TOKEN=)[^ &"]+/\1<скрыто>/Ig'
    section() { printf '\n===== %s =====\n' "$1"; }
    (
        set +e +o pipefail  # show everything even when some checks fail
        section "Версия"
        echo "бот $(cat VERSION), git $(git log -1 --format='%h %cd' --date=short 2>/dev/null)"
        section "Контейнеры"
        docker compose ps --format '{{.Name}}: {{.Status}}' 2>&1
        section "Настройки (.env без токенов и ID)"
        grep -vE '^(BOT_TOKEN|ADMIN_IDS|DDNS_TOKEN)=' .env
        section "Порты"
        ss -ltnupH 2>/dev/null | grep -E "xray|amneziawg|caddy|python" | awk '{print $1, $5, $7}'
        section "Ядра"
        docker exec vpnbot-lite sh -c 'for b in xray amneziawg-go; do
            p=/data/bin/$b; [ -x "$p" ] || p=/opt/bin/$b
            printf "%s: " "$b"; case $b in xray) $p version | head -1;;
            *) $p --version 2>&1 | head -1;; esac; done' 2>&1
        section "AmneziaWG"
        docker exec vpnbot-lite sh -c 'now=$(date +%s); /opt/bin/awg show awg0 latest-handshakes 2>&1 |
            awk -v now="$now" "NF == 2 && \$2 ~ /^[0-9]+\$/ {n++; if (\$2 > 0 && now - \$2 < 180) a++} END {print n+0, \"клиентов, на связи за 3 минуты:\", a+0}"' 2>&1
        echo "ip_forward=$(cat /proc/sys/net/ipv4/ip_forward), congestion=$(cat /proc/sys/net/ipv4/tcp_congestion_control)"
        section "Сертификат подписки"
        if [ -n "$(env_get SUB_DOMAIN)" ]; then
            echo | openssl s_client -connect "127.0.0.1:$(env_port SUB_HTTPS_PORT 2443)" \
                -servername "$(env_get SUB_DOMAIN)" 2>/dev/null | openssl x509 -noout -issuer -enddate 2>&1
        else
            echo "https для подписок не включён (./vpn.sh https)"
        fi
        section "Система"
        uptime
        free -h | head -2
        df -h / | tail -1
        timedatectl 2>/dev/null | grep -E "Universal time|synchronized"
        section "Лог бота (последние 30 строк)"
        docker compose logs --tail 30 --no-log-prefix vpnbot 2>&1
        for f in data/logs/*.log; do
            [ -f "$f" ] || continue
            section "Лог $(basename "$f" .log) (последние 20 строк)"
            tail -n 20 "$f"
        done
    ) 2>&1 | sed -E "$mask"
}

image_ref() {  # ghcr.io/<owner>/vpnbot-lite:<branch> — built by GitHub Actions from this repository
    local remote branch owner
    remote="$(git remote get-url origin 2>/dev/null || true)"
    [[ "$remote" == *github.com* ]] || return 0
    owner="$(echo "$remote" | sed -E 's#^(git@github.com:|https://github.com/)##; s#/.*##' | tr '[:upper:]' '[:lower:]')"
    branch="$(git rev-parse --abbrev-ref HEAD | tr '/' '-')"
    echo "ghcr.io/$owner/vpnbot-lite:$branch"
}

get_image() {
    local image ver
    image="$(env_get VPNBOT_IMAGE)"
    if [ -n "$image" ] && [ "$image" != "vpnbot-lite:local" ] && docker compose pull -q vpnbot 2>/dev/null; then
        ver="$(docker run --rm --entrypoint cat "$image" /srv/VERSION 2>/dev/null)"
        if [ "$ver" = "$(cat VERSION)" ]; then
            log "Скачан готовый образ $ver"
            return
        fi
        log "Готовый образ ещё не обновился на GitHub (там ${ver:-?}, нужна $(cat VERSION)) — собираю сам"
    else
        log "Готового образа нет — собираю на сервере (10–20 минут)"
    fi
    docker compose build --pull
}

cmd_cleanup() {
    need_root "$@"
    local before after
    before="$(df -B1 --output=used / | tail -1)"
    docker image prune -a -f >/dev/null 2>&1 || true     # только образы, которые не использует ни один контейнер
    docker builder prune -a -f >/dev/null 2>&1 || true
    journalctl --vacuum-size=200M >/dev/null 2>&1 || true
    apt-get clean >/dev/null 2>&1 || true
    find /var/log -type f \( -name '*.gz' -o -name '*.[0-9]' -o -name '*.old' \) -delete 2>/dev/null || true
    after="$(df -B1 --output=used / | tail -1)"
    echo "freed=$(( before > after ? before - after : 0 )) used_pct=$(df --output=pcent / | tail -1 | tr -dc 0-9)" \
        > data/cleanup.result
    log "Освобождено: $(( (before > after ? before - after : 0) / 1048576 )) МБ, диск занят на $(df --output=pcent / | tail -1 | tr -d ' ')"
}

migration_state=/var/lib/vpnbot-lite-migration

migration_host() {
    python3 "$DIR/scripts/migration_host.py" "$1" --project "$DIR"
}

prepare_migration() {
    need_root
    [ ! -e .env ] && [ ! -e data ] || die "требуется чистый каталог проекта"
    [ -c /dev/net/tun ] || die "на VPS отсутствует /dev/net/tun"
    command -v python3 >/dev/null && command -v openssl >/dev/null || die "установите python3 и openssl"
    install_docker
    install -d -m 700 "$migration_state"
    local image
    image="$(image_ref)-$(cat VERSION)"
    if ! docker pull "$image"; then
        docker build -t "$image" .
    fi
    [ "$(docker run --rm --entrypoint cat "$image" /srv/VERSION)" = "$(cat VERSION)" ] || die "версия образа отличается"
    docker pull caddy:2.10-alpine
    cmd_migration_save_baseline preload
    docker image inspect --format '{{.Id}}' "$image" > "$migration_state/image"
    cat > /etc/systemd/system/vpnbot-lite-migration.service <<EOF
[Unit]
Description=VPN Bot Lite migration receiver
After=network-online.target docker.service

[Service]
WorkingDirectory=$DIR
ExecStart=/usr/bin/python3 "$DIR/scripts/migration_transfer.py" prepare --project "$DIR" --state "$migration_state"
Restart=on-failure
UMask=0077

[Install]
WantedBy=multi-user.target
EOF
    systemctl daemon-reload
    if [ -e "$migration_state/transport.json" ]; then
        systemctl stop vpnbot-lite-migration.service
        if ! migration_host reset-pairing; then
            systemctl start vpnbot-lite-migration.service
            return 1
        fi
    fi
    systemctl enable vpnbot-lite-migration.service
    systemctl restart vpnbot-lite-migration.service
    log "Разрешите TCP 24443 от исходного VPS в сетевом экране хостера и в UFW."
    for _ in $(seq 20); do
        if python3 "$DIR/scripts/migration_transfer.py" show-code --state "$migration_state" 2>/dev/null; then return; fi
        sleep 1
    done
    die "код недоступен: проверьте systemctl status vpnbot-lite-migration и migration-status"
}

migration_start_target() {
    need_root
    [ -s "$migration_state/image" ] || die "отсутствует подготовленный образ"
    local image
    image=$(image_ref)
    [ -n "$image" ] || image=vpnbot-lite:local
    docker tag "$(cat "$migration_state/image")" "$image"
    env_set VPNBOT_IMAGE "$image"
    tune_kernel
    open_firewall
    if [ "$(env_get COMPOSE_PROFILES)" = https ] && command -v ufw >/dev/null && ufw status | grep -q 'Status: active'; then
        ufw allow 80/tcp
        ufw allow "$(env_port SUB_HTTPS_PORT 2443)/tcp"
    fi
    install_update_unit
    rm -f data/migration.started
    touch data/migration.startup
    docker compose up -d --wait --wait-timeout 150
    for _ in $(seq 30); do
        if [ -f data/migration.started ]; then
            rm -f data/migration.started
            return
        fi
        sleep 1
    done
    die "новый бот не подтвердил готовность Telegram и ядер VPN"
}

cmd_update() {
    if [ -f data/migration.request ] && [ -f data/update.request ]; then
        rm -f data/update.request
        migration_host dispatch
        return
    fi
    migration_host guard
    # the bot asks for a cleanup or a rollback through the same systemd unit as for an update
    if grep -q '^cleanup' data/update.request 2>/dev/null; then
        rm -f data/update.request
        cmd_cleanup
        return
    fi
    if grep -q '^rollback' data/update.request 2>/dev/null; then
        rm -f data/update.request
        cmd_rollback
        return
    fi
    local auto=""   # a night auto-update from the bot: roll back by itself if the new bot does not start
    grep -q '^auto' data/update.request 2>/dev/null && auto=1
    rm -f data/update.request
    local old_head old_ver image
    old_head="$(git rev-parse HEAD 2>/dev/null || true)"
    old_ver="$(cat VERSION)"
    image="$(env_get VPNBOT_IMAGE)"
    # keep the running image: rollback needs neither GitHub nor a rebuild
    if [ -n "$image" ] && docker image inspect "$image" >/dev/null 2>&1; then
        docker tag "$image" vpnbot-lite:previous
    fi
    if [ -d .git ] || git rev-parse --git-dir >/dev/null 2>&1; then
        log "Скачиваю новую версию"
        git pull --ff-only
    fi
    sync_vless
    if [ "$(id -u)" -eq 0 ]; then  # новые версии могут требовать новых портов/настроек ядра
        [ -n "$(env_get AWG_PORT)" ] || env_set AWG_PORT 51820
        tune_kernel
        open_firewall
    fi
    [ -n "$(env_get VPNBOT_IMAGE)" ] || env_set VPNBOT_IMAGE "$(image_ref)"
    get_image
    docker compose up -d
    # Caddy reads the Caddyfile (and the decoy site's 404 rules) only at start: apply a changed one now
    docker compose exec -T caddy caddy reload --config /etc/caddy/Caddyfile --adapter caddyfile >/dev/null 2>&1 || true
    docker image prune -f >/dev/null || true
    if [ -n "$old_head" ] && [ "$(cat VERSION)" != "$old_ver" ]; then
        echo "$old_head $old_ver" > data/rollback.info   # what ./vpn.sh rollback returns to
    fi
    log "Обновлено до $(cat VERSION)"
    if [ -n "$auto" ] && [ "$(cat VERSION)" != "$old_ver" ] && ! wait_healthy "$(cat VERSION)"; then
        echo "новая версия $(cat VERSION) не запустилась за 10 минут" > data/autorollback.reason
        log "Бот $(cat VERSION) не запустился — возвращаю $old_ver"
        cmd_rollback
    fi
}
wait_healthy() {
    # the bot writes data/heartbeat "<version> <unix time>" every minute; wait up to 10 minutes for the new one
    local want="$1" v t i
    for i in $(seq 60); do
        sleep 10
        [ -s data/heartbeat ] || continue
        v="" t=""
        read -r v t < data/heartbeat || true
        case "$t" in ''|*[!0-9]*) continue ;; esac
        if [ "$v" = "$want" ] && [ $(( $(date +%s) - t )) -lt 180 ]; then
            return 0
        fi
    done
    return 1
}

# A freshly migrated host has no previous container. Keep a verified 1.38.3
# image locally before handing it the production domain.
cmd_migration_save_baseline() {
    local head=003d4b68d23584ce6f31f01302a01613dcd3a20f ver=1.38.3
    local image=ghcr.io/proffesor24/vpnbot-lite:main-1.38.3 tree
    [ "$(git show "$head:VERSION")" = "$ver" ] || die "для отката нужен полный git clone с версией 1.38.3"
    if [ "$(docker run --rm --pull=never --network none --entrypoint cat vpnbot-lite:previous /srv/VERSION 2>/dev/null || true)" != "$ver" ]; then
        if ! docker image inspect "$image" >/dev/null 2>&1 && ! docker pull "$image"; then
            tree=$(mktemp -d)
            if ! git archive "$head" | tar -x -C "$tree" || ! docker build -t "$image" "$tree"; then
                rm -rf -- "$tree"
                die "не удалось подготовить образ отката 1.38.3"
            fi
            rm -rf -- "$tree"
        fi
        [ "$(docker run --rm --network none --entrypoint cat "$image" /srv/VERSION)" = "$ver" ] || die "неверная версия образа отката"
        docker tag "$image" vpnbot-lite:previous
    fi
    if [ "${1:-}" = preload ]; then return; fi
    mkdir -p data
    printf '%s %s\n' "$head" "$ver" > data/rollback.info.tmp
    mv -f data/rollback.info.tmp data/rollback.info
}

cmd_rollback() {
    local head ver image base
    [ -s data/rollback.info ] || die "нет сохранённой предыдущей версии (откат возможен после обновления)"
    read -r head ver < data/rollback.info
    image="$(env_get VPNBOT_IMAGE)"
    [ -n "$image" ] || image="vpnbot-lite:local"
    log "Возвращаю версию $ver (сейчас $(cat VERSION))"
    if docker image inspect vpnbot-lite:previous >/dev/null 2>&1 \
        && [ "$(docker run --rm --entrypoint cat vpnbot-lite:previous /srv/VERSION 2>/dev/null)" = "$ver" ]; then
        docker tag vpnbot-lite:previous "$image"
        log "Образ $ver взят с этого сервера"
    else
        base="${image%:*}"
        if [ "$image" != "vpnbot-lite:local" ] && docker pull -q "$base:$(git rev-parse --abbrev-ref HEAD | tr '/' '-')-$ver" >/dev/null 2>&1; then
            docker tag "$base:$(git rev-parse --abbrev-ref HEAD | tr '/' '-')-$ver" "$image"
            log "Образ $ver скачан с GitHub"
        else
            image=""   # build after checking out the old code
        fi
    fi
    git reset -q --hard "$head"   # code and VERSION of the old version; the next ./vpn.sh update goes forward again
    if [ -z "$image" ]; then
        log "Готового образа $ver нет — собираю на сервере (10–20 минут)"
        docker compose build
    fi
    docker compose up -d --force-recreate
    rm -f data/rollback.info
    log "Откат готов: работает версия $ver. Вернуться на новую: ./vpn.sh update"
}

case "${1:-}" in
    install|restart|rollback|https|https-cert|ddns|stealth|import-awg)
        if [ -d "$migration_state" ]; then migration_host guard; fi ;;
esac

case "${1:-}" in
    install) shift; cmd_install "$@" ;;
    update) cmd_update; exit 0 ;;
    https) shift; cmd_https "$@" ;;
    https-cert) shift; cmd_https_cert "$@" ;;
    ddns) shift; cmd_ddns "$@" ;;
    stealth) shift; cmd_stealth "$@" ;;
    doctor) cmd_doctor ;;
    cleanup) cmd_cleanup ;;
    prepare-migration) prepare_migration ;;
    migration-status) need_root; migration_host status ;;
    migration-recover) need_root; migration_host recover ;;
    migration-start-target) migration_start_target ;;
    migration-save-baseline) need_root; cmd_migration_save_baseline ;;
    rollback) need_root; cmd_rollback; exit 0 ;;
    import-awg) shift; cmd_import_awg "$@" ;;
    restart) cmd_restart ;;  # пересоздать: подхватывает изменения .env (и VLESS=0 — только AmneziaWG)
    stop) docker compose down ;;
    status) docker compose ps ;;
    logs) docker compose logs -f --tail=200 ;;
    *) sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//'; exit 1 ;;
esac
