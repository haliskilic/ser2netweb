---
title: "Komut satırı seçenekleri ve ortam değişkenleri"
description: "ser2netweb'in komut satırında aldığı seçenekler (--data-dir, --config, --set-password, …) ve okuduğu ortam değişkenleri."
---

**🌐 [Türkçe](command-line.md) · [English](../../user-guide/command-line.md)**

# Komut satırı seçenekleri ve ortam değişkenleri

ser2netweb'in komut satırında aldığı seçenekler ve okuduğu ortam değişkenleri.

## Komut satırı seçenekleri

`python3 ser2netweb.py [seçenekler]`, `ser2netweb-linux-x64 [seçenekler]`,
`ser2netweb-windows-x64.exe [seçenekler]` (`--help` hepsini, `history verify`, `history export`
ve `backup decrypt` komutlarıyla birlikte listeler; her komutun kendi `--help`'i vardır).
Başlatma script'inin
2.9.x'e kadarki adı `ser2net.py` da çalışmaya devam eder ve aynısını yapar; onu kullanan
unit'ler ve script'ler değişiklik gerektirmez:

| Seçenek | Ne yapar |
|---|---|
| `--data-dir KLASÖR` | `config.json`, yedekleri, log'lar ve trace'lerin yeri (varsayılan: `ser2netweb.py`'nin ya da binary'nin yanındaki `data/`, Scoop'unki için onun persist klasöründe; `.deb` / `.rpm` / AUR paketininki için `/var/lib/ser2netweb`; `packaging/` içindeki tariflerle derlenmiş bir dağıtım paketi için o paketin servisinin veri dizini (`/var/lib/ser2netweb`; FreeBSD'de `/var/db/ser2netweb`, MacPorts'ta `/opt/local/var/db/ser2netweb`; daha eski bir paketin bıraktığı gibi yalnızca kullanıcının veri klasöründe bir `config.json` varken o klasör; `--about` o zaman `Build: distribution package (<dağıtımın adı>)` der, bkz. [docs/tr/maintainers/PACKAGING.md](../maintainers/PACKAGING.md)); pip / pipx, winget ya da Chocolatey kurulumu için kullanıcının veri klasörü, bkz. [*pipx / pip*](install.md#pipx--pip) ve [*Windows paket yöneticileri*](install.md#windows-paket-yöneticileri-winget-scoop-chocolatey); Homebrew'unki için `$(brew --prefix)/var/ser2netweb` ya da 3.0.0'ın orada kullandığı kullanıcı veri klasörü, bkz. [*Homebrew*](install.md#homebrew-macos-linux); snap'inki için, root olarak, `/var/snap/ser2netweb/common/data`); ser2netweb'e kendine ait bir klasör verin |
| `--config DOSYA` | başka bir yerdeki `config.json`; veri klasörü o zaman onun klasörüdür |
| `--reconfigure` | yönetim arayüzünün adresini ve portunu konsolda yeniden sorar, sonra başlar |
| `--online` | bağımlılık kurulumu `vendor/wheels/`'te olmayan bir wheel için PyPI'ye başvurabilir (kaynak kurulum) |
| `--no-bootstrap` | bağımlılık kurulumunu atlar (paketler zaten yüklü) |
| `--version` | sürümü yazıp çıkar |
| `--about` | Python, OpenSSL ve bileşenlerin sürümlerini ve her birinin nereden yüklendiğini yazar |
| `--licenses` | ser2netweb'in ve içindeki her bileşenin lisans metinlerini yazar |
| `--healthcheck` | bu veri klasörünün çalışan kopyası `/healthz`'e yanıt veriyorsa 0, vermiyorsa 1 ile çıkar |
| `--set-password KULLANICI` | yerel bir hesabın parolasını belirler (hesap yoksa admin olarak açar), oturumlarını kapatır ve iki adımlı girişini kapatır; ser2netweb çalışırken de |
| `--sign-out-all` | web arayüzündeki bütün oturumları kapatır (yeni oturum anahtarı) |
| `--reload` | bu veri klasörüyle çalışan ser2netweb'in `config.json`'u yeniden uygulamasını sağlar (SIGHUP ve `systemctl reload` da aynısını yapar) |
| `--check-update` | `config.json`'daki kaynaklarla (varsayılan GitHub) daha yeni bir sürüm olup olmadığına hemen bakar ve bu kurulumun nasıl güncelleneceğini söyler; çıkış 0 güncel, 2 daha yeni bir sürüm var, 1 kontrol başarısız ya da reddedildi (bkz. [*Güncellemeler*](updates.md)) |
| `--make-update-mirror KLASÖR`, `--version X` | en son sürümü (ya da X'i) GitHub'dan `SHA256SUMS` ve GitHub onaylarıyla kontrol ederek KLASÖR'e doldurur; güncelleme kaynağı o klasör olan düğümler için (bkz. [*Güncellemeler*](updates.md)); `--version` tek başına sürümü yazar |
| `--update`, `--version X`, `--from KLASÖR`, `--yes` | daha yeni bir sürüm olup olmadığına bakar, bu kuruluma ait dosyayı indirip doğrular ve kurar; bu tür kurulum bir güncellemeyi kendi kendine kurabiliyorsa (Windows exe'si ve servisi, Linux binary'si, bir pip ortamı; değilse bunu söyler); `--yes` verilmedikçe önce sorar; `--version X`: yalnızca o sürüm; `--from KLASÖR`: `config.json`'daki kaynaklar yerine bir klasörden; çıkış 0 kuruldu ya da güncel, 1 kurulmadı (bkz. [*Güncellemeler*](updates.md)) |
| `--install-service`, `--uninstall-service`, `--service-name AD`, `--allow-unsafe-location` | Windows servisi ([`docs/tr/WINDOWS.md`](../WINDOWS.md)) |

`--set-password`, `--sign-out-all`, `--reload`, `--about`, `--licenses`, `--version`,
`--healthcheck`, `--check-update`, `--make-update-mirror` ve `--update` işini yapıp çıkar;
diğerleri ser2netweb'i başlatır.

## Ortam değişkenleri

Bir konteynerin, servis unit'inin ya da bir script'in bir çalıştırma için verdiği ayarlar
(her biri kendi özelliğiyle birlikte anlatılıyor):

| Değişken | Ne ayarlar |
|---|---|
| `SER2NETWEB_BIND_IP`, `SER2NETWEB_PORT` | yönetim arayüzünün adresi ve portu; her açılışta `config.json`'un önüne geçer (`*`: IPv4 ve IPv6 bütün arayüzler); her biri tek başına da çalışır: yalnızca port verilirse bağlanılan IP `config.json`'daki kalır (3.0.0, bağlanılacak IP verilmeden ayarlanan portu yok sayıyordu) |
| `SER2NETWEB_ADMIN_PASSWORD_FILE`, `SER2NETWEB_ADMIN_USER` | hiç hesap yokken ilk admin hesabı, bir dosyadan (Docker secret) |
| `SER2NETWEB_NODE_NAME` | bu kopyanın adı |
| `SER2NETWEB_PUBLIC_URL`, `SER2NETWEB_TRUSTED_PROXIES` | Ayarlar → Reverse proxy'nin ayarladıkları |
| `SER2NETWEB_LOG_STDOUT=off` | log satırları yalnızca `all.log`'da |
| `SER2NETWEB_LOW_PORTS=1` | Docker: host ağında 1024 altı portlar |
| `SER2NETWEB_LOOP_WATCHDOG` | event loop watchdog'unun saniye cinsinden sınırı (en az 10; `0`: kapalı) |
| `SER2NETWEB_WINDOWS_LOOP=proactor`, `SER2NETWEB_WINDOWS_SERIAL=pyserial` | Windows: olay döngüsü, seri port sınıfı |
| `SER2NETWEB_LIB_OVERRIDE` | Python modülleri gömülü olanlardan önce yüklenen bir klasör (ldap3, LGPL) |
| `SER2NETWEB_SOURCE_URL` | değiştirilmiş bir kopya için alt bilgideki kaynak kod bağlantısı |
| `SER2NETWEB_ARCHIVE_FOLDERS` | bir klasör arşiv hedefinin kullanabileceği klasörler (`:` ile ayrılır, Windows'ta `;`; bkz. [*Arşiv hedefleri*](archives.md)) |

2.9.x'e kadar adları `SER2NET_` ile başlıyordu (`SER2NET_BIND_IP` vb.). Eski adlar
çalışmaya devam ediyor; onları kullanan compose dosyaları, unit'ler ve script'ler değişiklik
gerektirmez. Bir değişkenin iki adı birden ayarlıysa `SER2NETWEB_` ile başlayan geçerlidir,
boş bir değer verilmiş olsa bile.

---

**Sonraki:** [Kullanım](usage.md) · **İlgili:** [Kurulum & Çalıştırma](install.md) · [Servis olarak çalıştırma](service.md) · [Yapılandırma & durum dosyaları](configuration.md)
