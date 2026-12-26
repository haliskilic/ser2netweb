---
title: "Ağ cihazları ve kartlar için konsol sunucusu"
description: "Switch, router ve gömülü kartların seri konsollarına ser2netweb ile ağdan ulaşın: konsol başına telnet portu, tarayıcıda konsol, BREAK ve geçmiş."
---

**🌐 [Türkçe](console-server.md) · [English](../../use-cases/console-server.md)**

# Ağ cihazları ve kartlar için konsol sunucusu

Amaç: tek bir bilgisayardaki USB-seri adaptörlere bağlı switch, router ve gömülü kart seri
konsollarına ağdan — her port için bir telnet istemcisiyle ve tarayıcıdan — ulaşılır ve onları
kimin kullandığı kayıt altında kalır.

## Gerekenler

- Adaptörlerin bağlı olduğu bilgisayarda kurulu ve web arayüzü açık bir ser2netweb (bkz.
  [USB seri cihazı ağda paylaşma](share-serial-port.md), 1–2. adımlar).
- Her konsol için uygun konsol kablosuyla bir adaptör (ya da çok portlu bir adaptörün bir
  kanalı) ve her konsolun seri ayarları.
- Linux: değişmeyen cihaz adları. `/dev/serial/by-id/…` adı adaptörün seri numarasını
  izler; kendi seri numarası olmayan özdeş adaptörler ve çok portlu bir çipin (FT4232H)
  kanalları USB soketine göre ayırt edilir: `/dev/serial/by-path/…`.

## Adımlar

1. **Her konsola bir eşleme:** **Eşleme ekle**, **Seri ↔ Ağ**, konsolun portu ve ayarları,
   ağ modu `server`, protokol **`telnet`** (8 bit temiz; telnet istemcisinin BREAK'i seri
   hatta ulaşır) ve her konsola bir port, örneğin `4001`, `4002`, … Satırdaki **Diğer →
   Kopyala** bir sonraki boş portta devre dışı bir kopya oluşturur: seri portunu ve adını
   değiştirip başlatın.
2. **Erişim** (formun **İstemciler ve erişim** bölümü): **İzin verilen istemci IP’leri**;
   **En fazla bağlantı** (varsayılan 1); **Eski istemciyi at** yeni bir istemcinin en eski
   istemcinin
   (birinin açık bıraktığı bir oturumun) yerini almasını sağlar — izin verilen istemci IP'si
   girilmemişse porta ulaşabilen herkes bağlantıyı devralabilir, bu yüzden girin;
   **Yazabilen istemci IP'leri / CIDR'lar** dışındaki herkes yalnızca izler.
3. **Oluştur ve varsayılan olarak kaydet.**
4. **Bir telnet istemcisiyle bağlanın:** bilgisayarın adresine ve konsolun portuna. BREAK
   için PuTTY'nin *Special Command → Break*'i ya da telnet'te `send brk` (eşlemenin **BREAK süresi
   (ms)** ayarı değiştirilmediyse 0,25 sn sürer).
5. **Ya da tarayıcıyı kullanın:** satırdaki **Konsol** bir terminal açar (xterm.js); cihazın
   en son gönderdikleri hazır gelir. Operatörler cihaza yazar. **BREAK gönder** hattı aynı süre
   break durumuna sokar; yanındaki **▾** menüsünde uzun ya da tekrarlanan BREAK ve
   [Linux SysRq](../kilavuz/console.md#break-ve-sysrq) vardır. **DTR / RTS** menüsü eşlemenin
   [adlandırılmış eylemlerini](../kilavuz/console.md#dtr-rts-ve-sıfırlama-desenleri), örneğin bir
   kartın sıfırlanmasını uygular. Tek
   baytlık bir kod sayfasıyla gönderen bir cihaz için eşlemenin **Konsol metin
   kodlaması**'nı ayarlayın (**Trace ve konsol** bölümünde: ISO-8859-9, Windows-1254, CP857,
   ISO-8859-1, Windows-1252, CP437; varsayılan UTF-8).
6. **Sık yazdığınız komutları saklayın:** konsolun yanındaki **Komutlar** paneli kayıtlı
   komutları ve adım adım dizileri (gönder, bir metni bekle, doğrula, beklet, `{ipaddr}` gibi
   parametreler) tutar; bunlar sunucuda — bir eşlemede ya da aynı anda birkaçında — çalışır,
   XMODEM / YMODEM ile dosya da gönderir.
7. İsteğe bağlı: bir eşlemenin **İçerik uyarıları** (formunun **Alarmlar** bölümü)
   trafikteki bir metni, düzenli ifadeyi ya da hex baytları bildirir (günlük satırı,
   bildirim, geçmişte bir olay).

## Çalıştığını denetleyin

- Telnet istemcisi ve tarayıcı konsolu cihazın konsolunu gösterir; satırın **Gelen /
  Giden** sayaçları artar.
- **Geçmiş → Trafik geçmişi** her oturumu listeler: bir telnet istemcisini adresiyle, bir web
  konsolunu oturum açmış kullanıcıyla, bir komutu ya da diziyi onu başlatanla birlikte bir iş
  olarak. **Geçmiş → Günlük** eşlemenin başlatma, durdurma ve istemci kayıtlarını tutar.
- Bir dizinin çalışması işinde bir döküm bırakır.

## Sınırlar

- **Telnet ve raw TCP şifresizdir.** Konsolları izin listesiyle bir yönetim ağında tutun ya
  da eşlemeye TLS verin (istemci de TLS konuşmalıdır).
- **Raw TCP'de bant içi BREAK yoktur:** BREAK isteyen konsollar için `telnet` (ya da
  `rfc2217`) kullanın.
- **DTR'de sıfırlanan kartlar:** Linux'ta çekirdek port açılırken DTR ve RTS'yi yükseltir; bu
  yüzden RTS/DTR `off` yalnızca bu darbeyi kısaltır ve DTR'de sıfırlanan bir kart (bir
  Arduino) her açılışta sıfırlanır. Windows'ta `off` ayarlı bir hat hiç darbe vermez.
- **Son çıktıyı viewer'lar da görür**; yazılanı geri yansıtan bir cihazda yazılanlar da
  bunun içindedir. Eşleme formunda **Konsoldaki önceki çıktı (KB)** `0` yapılırsa kapanır.
- **Komutlar** paneli operatörler ve yöneticiler içindir ve cihaza yazan bir konsolda görünür
  (salt okunur bir eşlemede ya da Modbus ağ geçidinde değil).
- **Önyükleyici ortamı** (bir kartın U-Boot ortamını konsolu üzerinden okumak ve yazmak)
  **Önizleme**'dir: Debian'ın U-Boot sürümleriyle QEMU'da ve bir simülatörde denendi, gerçek
  kartlarda ve üretici U-Boot'larında henüz denenmedi; bir yönetici ayarlayana kadar otomatik
  reset kapalıdır ([Önyükleyici ortamı](../kilavuz/bootloader.md)).

## Başvuru

- [Kullanım](../kilavuz/usage.md) · [Özellikler: seri port ve ağ](../kilavuz/features.md#seri-port-ve-ağ)
- [Konsol komutları ve diziler](../kilavuz/console.md) ·
  [Trafik içeriği uyarıları](../kilavuz/content-alerts.md)
- [Seri ve ağ hatlarının trafik geçmişi](../kilavuz/line-history.md) ·
  [Trafik geçmişi](../kilavuz/traffic-history.md#geçmiş-sekmesi)
- [Güvenlik](../kilavuz/security.md) · [Linux'ta seri portlar](../LINUX-SERIAL.md#cihaz-adları)
