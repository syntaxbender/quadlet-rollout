#!/usr/bin/env bash
set -euo pipefail

project_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
repo_url=https://github.com/syntaxbender/quadlet-services.git
image=localhost/quadlet-rollout-webhook:2.0.0
domain=
email=
dns_domain=
dns_ip=
dns_zone=
dns_nsname=
dns_nsadmin=
accounts=()

die() { printf '%s\n' "$*" >&2; exit 1; }

usage() {
  printf '%s\n' 'Usage: sudo ./install.sh --domain deploy.example.com --email ops@example.com [--repo HTTPS_URL] [--image IMAGE] USER [USER ...]' \
    'Optional for account acme-dns: --acme-dns-domain example.com --acme-dns-listen-ip IPV4' \
    'Overrides: --acme-dns-zone NAME --acme-dns-nsname NAME --acme-dns-nsadmin NAME'
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --domain|--email|--repo|--image|--acme-dns-domain|--acme-dns-listen-ip|--acme-dns-zone|--acme-dns-nsname|--acme-dns-nsadmin)
      [[ $# -gt 1 && -n "$2" ]] || die "Missing value for $1"
      case "$1" in
        --domain) domain=$2 ;;
        --email) email=$2 ;;
        --repo) repo_url=$2 ;;
        --image) image=$2 ;;
        --acme-dns-domain) dns_domain=$2 ;;
        --acme-dns-listen-ip) dns_ip=$2 ;;
        --acme-dns-zone) dns_zone=$2 ;;
        --acme-dns-nsname) dns_nsname=$2 ;;
        --acme-dns-nsadmin) dns_nsadmin=$2 ;;
      esac
      shift 2 ;;
    --help|-h) usage; exit 0 ;;
    -*) die "Unknown option $1" ;;
    *) accounts+=("$1"); shift ;;
  esac
done

[[ ${#accounts[@]} -gt 0 ]] || die 'Specify at least one non-root service account.'
[[ "$domain" =~ ^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?$ && "$domain" == *.* ]] || die 'Invalid webhook domain.'
[[ "$email" =~ ^[^@[:space:]]+@[^@[:space:]]+$ ]] || die 'Specify a certificate contact email.'
[[ "$repo_url" =~ ^https://[A-Za-z0-9.:-]+/[A-Za-z0-9._/-]+$ ]] || die 'Use a public HTTPS configuration repository URL.'
[[ "$image" =~ ^[A-Za-z0-9._/:@-]+$ && "$image" != -* ]] || die 'Invalid image reference.'

if [[ -n "$dns_domain$dns_ip$dns_zone$dns_nsname$dns_nsadmin" ]]; then
  [[ -n "$dns_domain" && -n "$dns_ip" ]] || die 'Specify both --acme-dns-domain and --acme-dns-listen-ip.'
  [[ " ${accounts[*]} " == *" acme-dns "* ]] || die 'Include the acme-dns service account.'
  dns_zone=${dns_zone:-auth.$dns_domain}
  dns_nsname=${dns_nsname:-ns-acme.$dns_domain}
  dns_nsadmin=${dns_nsadmin:-postmaster.$dns_domain}
  label='[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?'
  for name in "$dns_domain" "$dns_zone" "$dns_nsname" "$dns_nsadmin"; do
    [[ ${#name} -le 253 && "$name" =~ ^($label\.)+$label$ ]] || die "Invalid ACME-DNS name: $name"
  done
  [[ "$dns_ip" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ && "$dns_ip" != 0.0.0.0 ]] || die 'Invalid --acme-dns-listen-ip IPv4 address.'
fi

[[ $EUID == 0 ]] || die 'Run the installer as root.'
if [[ -n "$dns_domain" ]]; then
  command -v ss >/dev/null && command -v ip >/dev/null || die 'ACME-DNS requires iproute2.'
  ip -o -4 address show | awk -v ip="$dns_ip" '
    { split($4, address, "/"); if (address[1] == ip) found = 1 }
    END { exit !found }
  ' || die 'Use an IPv4 address assigned to this host for --acme-dns-listen-ip.'
  [[ -d /etc/nginx/stream-conf.d ]] || die 'Enable the Nginx stream module and stream-conf.d include.'
  [[ ! -e /etc/nginx/stream-conf.d/acme-dns.conf ]] || die 'Existing unmanaged acme-dns.conf would duplicate DNS listeners.'
fi

for command in python3 podman nginx certbot openssl loginctl runuser systemctl git; do
  command -v "$command" >/dev/null || die "Required executable missing: $command"
done
/usr/bin/python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' || die 'Host Python 3.11 or newer is required.'
[[ -d /etc/nginx/sites-enabled && -d /etc/nginx/sites-available ]] || die 'Nginx must include /etc/nginx/sites-enabled/*.conf.'
for account in "${accounts[@]}"; do
  [[ "$account" =~ ^[a-z_][a-z0-9_-]*$ && "$account" != quadlet-rollout ]] || die "Invalid service account: $account"
  uid=$(id -u "$account") || die "Service account does not exist: $account"
  [[ "$uid" != 0 ]] || die 'Use non-root service accounts.'
done

settings=/etc/quadlet-rollout
data=/var/lib/quadlet-rollout
program=/usr/local/lib/quadlet-rollout/quadlet_rollout
install -d -o root -g root -m 0755 "$settings" "$data" "$data/state" "$data/state/quadlet" "$data/state/nginx"
install -d -o root -g root -m 0700 "$data/repositories"
install -d -o root -g root -m 0755 "$program"
install -o root -g root -m 0644 "$project_dir"/src/quadlet_rollout/*.py "$program/"
install -D -o root -g root -m 0755 "$project_dir/packaging/quadlet-rollout" /usr/local/sbin/quadlet-rollout
printf 'ROLLOUT_REPO_URL=%s\n' "$repo_url" > "$settings/repository.env"
chmod 0644 "$settings/repository.env"

if ! id quadlet-rollout >/dev/null 2>&1; then
  useradd --system --user-group --no-create-home --shell /usr/sbin/nologin quadlet-rollout
fi
install -d -o quadlet-rollout -g quadlet-rollout -m 0755 "$data/inbox"
if [[ ! -e "$settings/webhook.env" ]]; then
  (
    umask 077
    printf 'DEPLOY_SIGNING_KEY=%s\nDEPLOY_STATUS_TOKEN=%s\n' "$(openssl rand -hex 32)" "$(openssl rand -hex 32)" > "$settings/webhook.env"
  )
fi
chmod 0600 "$settings/webhook.env"

install -d -m 0755 /etc/systemd/user /etc/containers/systemd
install -m 0644 "$project_dir"/packaging/systemd/user/* /etc/systemd/user/
install -m 0644 "$project_dir"/packaging/systemd/system/* /etc/systemd/system/

if [[ "$image" == localhost/quadlet-rollout-webhook:2.0.0 ]]; then
  podman build -f "$project_dir/packaging/Containerfile" -t "$image" "$project_dir"
fi
sed -e "s|@IMAGE@|$image|g" -e "s|@UID@|$(id -u quadlet-rollout)|g" -e "s|@GID@|$(id -g quadlet-rollout)|g" \
  "$project_dir/packaging/quadlet-rollout-webhook.container.tmpl" \
  > /etc/containers/systemd/quadlet-rollout-webhook.container

stage=$(mktemp -d)
trap 'rm -rf -- "$stage"' EXIT
nginx_target=/etc/nginx/sites-available/quadlet-rollout-webhook.conf
nginx_link=/etc/nginx/sites-enabled/quadlet-rollout-webhook.conf
cert_path="/etc/letsencrypt/live/$domain"
install -d -m 0755 /var/www/certbot/.well-known/acme-challenge

activate_ingress() {
  if [[ -f "$nginx_target" ]]; then cp -p -- "$nginx_target" "$stage/previous.conf"; fi
  install -m 0644 "$stage/webhook.conf" "$nginx_target"
  local added_link=0
  if [[ ! -L "$nginx_link" ]]; then
    ln -s "$nginx_target" "$nginx_link"
    added_link=1
  fi
  if nginx -t && { systemctl reload nginx.service || { ! systemctl is-active --quiet nginx.service && systemctl start nginx.service; }; }; then
    rm -f -- "$stage/previous.conf"
    return
  fi
  if [[ -f "$stage/previous.conf" ]]; then
    install -m 0644 "$stage/previous.conf" "$nginx_target"
  else
    rm -f -- "$nginx_target"
  fi
  if ((added_link)); then rm -f -- "$nginx_link"; fi
  die 'Nginx ingress activation failed. Previous configuration restored.'
}

sed "s|@DOMAIN@|$domain|g" "$project_dir/packaging/nginx-webhook-http.conf.tmpl" > "$stage/webhook.conf"
if [[ ! -s "$cert_path/fullchain.pem" || ! -s "$cert_path/privkey.pem" ]]; then
  activate_ingress
  certbot certonly --webroot -w /var/www/certbot --cert-name "$domain" -d "$domain" \
    --email "$email" --agree-tos --non-interactive --keep-until-expiring --no-directory-hooks
fi
sed "s|@DOMAIN@|$domain|g" "$project_dir/packaging/nginx-webhook-https.conf.tmpl" >> "$stage/webhook.conf"
activate_ingress
install -D -m 0755 "$project_dir/packaging/certbot-nginx-reload" /etc/letsencrypt/renewal-hooks/deploy/10-quadlet-rollout-nginx

dns_updated=0
if [[ -n "$dns_domain" ]]; then
  # Public DNS values only. Both systemd managers read this root-owned file.
  printf 'ACME_DNS_DOMAIN=%s\nACME_DNS_NSNAME=%s\nACME_DNS_NSADMIN=%s\nACME_DNS_LISTEN_IP=%s\n' \
    "$dns_zone" "$dns_nsname" "$dns_nsadmin" "$dns_ip" > "$stage/acme-dns.env"
  if ! cmp -s "$stage/acme-dns.env" "$settings/acme-dns.env"; then
    install -m 0644 -o root -g root "$stage/acme-dns.env" "$settings/.acme-dns.env.new"
    mv -T "$settings/.acme-dns.env.new" "$settings/acme-dns.env"
    dns_updated=1
  fi
fi

systemctl daemon-reload
if ((dns_updated)); then
  # An already deployed Quadlet must reread its EnvironmentFile even if Git did not change.
  runtime=/run/user/$(id -u acme-dns)
  if [[ -S "$runtime/bus" ]]; then
    dns_ctl=(runuser -u acme-dns -- env "XDG_RUNTIME_DIR=$runtime"
      "DBUS_SESSION_BUS_ADDRESS=unix:path=$runtime/bus" systemctl --user)
    if [[ "$("${dns_ctl[@]}" show --property=LoadState --value acme-dns.service)" == loaded ]]; then
      "${dns_ctl[@]}" restart acme-dns.service
    fi
  fi
fi
/usr/local/sbin/quadlet-rollout user add "${accounts[@]}"
systemctl enable --now nginx-rollout.path nginx-rollout.service
systemctl restart quadlet-rollout-webhook.service
printf 'Webhook: https://%s\nCredentials: %s/webhook.env\n' "$domain" "$settings"
