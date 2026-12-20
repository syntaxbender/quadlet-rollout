# Quadlet Rollout

GitHub Actions, imzalı bir HTTPS isteği ile yeni sürümü bildirir. Tek webhook konteyneri isteği diske yazar. Hosttaki systemd, dosya değişince ilgili kullanıcıların rootless Quadlet servisini ve root Nginx servisini bir kez çalıştırır.

## Kurulum

Hostta Python 3.11+, Git, Quadlet destekli Podman, systemd, Nginx, OpenSSL ve Certbot gerekir. Nginx ana yapılandırması `/etc/nginx/sites-enabled/*.conf` dosyalarını dahil etmelidir. Kullanıcı hesapları ve rootless Podman için subordinate UID/GID aralıkları sunucuda hazır olmalıdır. Webhook domain'i bu sunucuya yönelmeli ve HTTP-01 doğrulaması için 80 numaralı port ulaşılabilir olmalıdır.

```sh
sudo ./install.sh --domain deploy.example.com --email ops@example.com ccrstack
```

Kurulum `syntaxbender/quadlet-services` reposunu varsayar. Başka bir public HTTPS reposu için `--repo`, önceden hazırlanmış webhook imajı için `--image` verilebilir. Kurulum Nginx ingress'ini ve webhook sertifikasını hazırlar, webhook'u loopback portunda başlatır, kullanıcılar için linger ve systemd birimlerini etkinleştirir.

Root'a özel `/etc/quadlet-rollout/webhook.env` dosyasındaki `DEPLOY_SIGNING_KEY` ve `DEPLOY_STATUS_TOKEN` değerlerini konfigürasyon reposunun GitHub Actions secret'larına ayrı ayrı ekle. `DEPLOY_URL` değeri webhook'un HTTPS kök adresidir. Daha sonra konfigürasyon reposundaki rollout workflow'unu `main` dalında çalıştır.

## İsteğe bağlı ACME-DNS sunucusu

Webhook ilk sertifikasını HTTP-01 ile alır. ACME-DNS kullanacaksan yukarıdaki
kurulum komutunun yerine aşağıdaki komutu çalıştır. Önceden hazırlanmış
`acme-dns` hesabı, Nginx stream modülü, `iproute2` ve dışarıdan erişilebilen
TCP ve UDP 53 gerekir. Örnekteki adresi `ip -4 address` çıktısındaki DNS
trafiğini karşılayan adresle değiştir. NAT arkasında bu adres özel IP olabilir.

```sh
sudo ./install.sh --domain deploy.example.com --email ops@example.com \
  --acme-dns-domain example.com --acme-dns-listen-ip 192.0.2.10 acme-dns
```

Rollout sunucuya özgü dört değeri `/etc/quadlet-rollout/acme-dns.env` dosyasına
yazar. Bu dosyayı root yönetir ve tüm kullanıcılar okuyabilir. Gizli bilgi
ekleme. `--acme-dns-zone`, `--acme-dns-nsname` ve `--acme-dns-nsadmin` ile
`auth.example.com`, `ns-acme.example.com` ve `postmaster.example.com` varsayılanlarını
değiştirebilirsin. Kurulumu DNS parametreleri olmadan tekrarlamak ayarları korur.

İlk dağıtım için GitHub Actions secret'larını tanımlayıp `quadlet-services`
deposunda `rollout-notify` iş akışını çalıştır. Ayarlar değiştiğinde de iş
akışını yeniden çalıştır. Yeni commit gerekmez.

* `acme-dns` kullanıcısının agent'ı GHCR imajını Quadlet ile başlatır.
  Veritabanı `~acme-dns/containers/acme-dns/data/` altında kalır. Yerel
  kayıt API'sine `http://127.0.0.1:18081` üzerinden erişilir.
* Nginx agent'ı `nginx/stream/acme-dns.conf.tmpl` şablonuna IPv4 adresini
  yerleştirir ve `/etc/nginx/stream-conf.d/quadlet-rollout-acme-dns.conf`
  dosyasını uygular. TCP ve UDP 53 trafiğini `127.0.0.1:1053` adresine aktarır.
  Dinleyiciler açılamazsa önceki yapılandırmayı geri yükler. Başka bir sitenin
  sertifikası alınamazsa dağıtım hata bildirir ve çalışan DNS yönlendirmesi korunur.

DNS sağlayıcında `ns-acme.example.com` için sunucunun genel IPv4 adresine A,
`auth.example.com` için `ns-acme.example.com` hedefine NS kaydı ekle. Posta
sertifikasında DNS-01 kullanacaksan çalışan API'ye `acme-dns-client` ile
kaydol ve istemcinin verdiği CNAME kaydını ekle.

## Kullanıcı ekleme ve çıkarma

Linux hesabını ve rootless Podman önkoşullarını Shman ile hazırla. Rollout'a kayıt için aynı hesabın `quadlet-containers/<user>/` tanımlarını konfigürasyon reposunun `main` dalına ekle ve sunucuda şu komutu çalıştır.

```sh
sudo quadlet-rollout user add yeni-app
sudo quadlet-rollout user remove eski-app
```

`user add` mevcut hesabın linger ayarını ve rollout birimlerini etkinleştirir. Son bildirim varsa deploy servisini başlatır. `user remove` yalnızca rollout birimlerini durdurur ve hesabı pipeline'ın beklediği hedefler arasından çıkarır. Linux hesabının yaşam döngüsünü Shman yönetir. Çıkarılan hesabın durumu `/var/lib/quadlet-rollout/inactive/quadlet/` altında arşivlenir. Aynı hesap aynı UID ile yeniden eklenirse durum geri yüklenir. Bu komutlar için domain veya sertifika ayarı gerekmez.

## Konfigürasyon

| Repo yolu | İşlev |
| --- | --- |
| `quadlet-containers/<user>/.config/containers/systemd/*.container` | Kullanıcının Quadlet birimleri |
| `quadlet-containers/<user>/.config/systemd/user/*.{service,timer}` | Kullanıcının destek birimleri |
| `nginx/http/*.conf`, `nginx/https/*.conf` | Nginx site tanımları |
| `nginx/stream/*.conf` | Nginx TCP/UDP yönlendirmeleri |
| `nginx/cert-bundles/*.env` | `CERT_NAME`, `CERT_EMAIL`, `DOMAINS` alanlarıyla sertifika tanımı |

Uygulama sırları ve veri hacimleri servis hesabında hazırlanır. Agent unit'leri kopyalar, koşulu sağlanmayan isteğe bağlı birimleri atlar ve yönettiği birimler arasında kaldırılanları durdurur. Birimler normal Quadlet/systemd bağımlılıklarıyla çalışır.

Stream dosyaları `server { ... }` gibi iç direktifleri içerir. Hostta stream modülü
yüklü olmalı ve ana yapılandırmadaki `stream { ... }` bloğu
`include /etc/nginx/stream-conf.d/*.conf;` satırını içermelidir. Shman'ın
`--install server --nginx` seçeneği bu yapıyı hazırlar. Rollout HTTP ve stream
yapılandırmalarını birlikte doğrular ve hata durumunda önceki sürüme döner.

Nginx vhost'ları sertifikayı `/etc/letsencrypt/live/<CERT_NAME>/` yolundan kullanır. İlgili tüm domain'ler `/.well-known/acme-challenge/` için `/var/www/certbot` dizinini sunmalıdır. Aday yapılandırma mevcut vhost'larla birlikte test edilir. Başarısız doğrulama veya reload'da önceki include geri yüklenir. Sertifika kapsamını daraltmak için yeni bir `CERT_NAME` ve yeni vhost referansı birlikte kullanılır. Düzenli yenilemeyi Certbot timer'ı sürdürür.

Konfigürasyon reposundaki hosta özel Nginx girdileri de önceden hazırlanmalıdır. Örneğin mevcut varsayılan HTTPS vhost'u `/etc/nginx/ssl/nginx.crt` ve `/etc/nginx/ssl/nginx.key` dosyalarını bekler. Repo bir `default_server` sağlıyorsa o adres ve port için hostta yalnızca bir varsayılan vhost etkin olmalıdır. Sertifika yenilemesi için hostun Certbot zamanlayıcısı etkin olmalıdır.

## Durum ve hata ayıklama

`POST /deploy`, bildirim atomik olarak kaydedildiğinde `202` döndürür. Var olan `X-Deploy-Sha` ve `X-Deploy-Time-UTC` başlıklarıyla birlikte `X-Deploy-Signature` başlığı kullanılır. İmza, UTC zaman damgası ve SHA'nın aralarına bir satır sonu konularak HMAC-SHA256 ile hesaplanır. `GET /deploy/status`, `Authorization: Bearer` başlığındaki durum tokenıyla okunur. Pipeline her hedefin sonucunu aynı bildirim kimliğiyle takip eder.

| Dosya | Yazan |
| --- | --- |
| `/var/lib/quadlet-rollout/inbox/deploy_request.json` | Webhook |
| `/var/lib/quadlet-rollout/state/quadlet/<user>/deploy_state.json` | İlgili Linux kullanıcısı |
| `/var/lib/quadlet-rollout/state/nginx/deploy_state.json` | Root Nginx agent'ı |

Kullanıcı logları kendi oturumunda `journalctl --user -u quadlet-agent.service`, Nginx logları `journalctl -u nginx-rollout.service` ile okunur. Bir *failed* denemeyi yeniden çalıştırmak için pipeline'ı tekrar çalıştır. Başarıyla uygulanmış aynı hedef commit, unit'leri tekrar başlatmaz.

## Geliştirme

```sh
python3 -m pip install -e '.[webhook,test]'
ruff check .
pytest
```
