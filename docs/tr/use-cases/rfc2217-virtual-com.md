---
title: "Sanal COM portları için RFC 2217 sunucusu"
description: "Bir seri portu ser2netweb ile RFC 2217 üzerinden sunun: pySerial, Linux'ta ttynvt, Windows'ta com0com ve hub4com uzak programa yerel COM ya da tty portu verir."
---

**🌐 [Türkçe](rfc2217-virtual-com.md) · [English](../../use-cases/rfc2217-virtual-com.md)**

# Sanal COM portları için RFC 2217 sunucusu

Amaç: başka bir bilgisayardaki program yerel bir COM portu, bir tty ya da pySerial'in
`rfc2217://` adresini açar; belirlediği baud hızı, parity, RTS ve DTR uzaktaki seri cihaza
ulaşır.

## Gerekenler

- Seri cihazın bağlı olduğu bilgisayarda kurulu ve web arayüzü açık bir ser2netweb (bkz.
  [USB seri cihazı ağda paylaşma](share-serial-port.md), 1–2. adımlar).
- İstemcide şunlardan biri: pySerial (Python programları); ttynvt (Linux: bir CUSE karakter
  aygıtı, özgür ve açık kaynak — dağıtımın paketlemediği yerde kaynağından derleyin);
  hub4com'un `com2tcp-rfc2217.bat` betiğiyle com0com (Windows, ücretsiz); ya da RFC 2217
  konuşan ticari bir sanal COM sürücüsü.

## Adımlar

1. **Eşlemeyi ekleyin:** **Eşleme ekle**, **Seri ↔ Ağ**, seri port ve ayarları (başlangıç
   değerleridir: istemci onları değiştirir), ağ modu `server`, protokol **`rfc2217`**, bir
   TCP portu, örneğin `4001`. **İzin verilen istemci IP’leri**'ni girin (**İstemciler ve
   erişim** bölümünde).
2. **İstemcinin geride ne bırakacağını seçin** (formun **Veri işleme** ve **Bağlantılar**
   bölümleri):
   - varsayılan olarak bir istemcinin yaptığı ayarlar, o ayrıldıktan sonra da port yeniden
     açılana kadar portta kalır;
   - **RFC 2217 istemcisi ayrılınca seri port ayarlarını geri yükle**
     (`options.rfc2217_restore_on_disconnect`) eşlemenin baud hızını, veri bitlerini,
     parity'sini, stop bitlerini ve akış denetimini geri koyar; böylece sonraki istemci, web
     konsolu, MQTT ve trace eşlemenin ayarlarını görür (RTS/DTR olduğu gibi kalır);
   - **Seri cihaz yokken istemcilerin bağlantısını kes**
     (`network.disconnect_without_device`, varsayılan olarak kapalı) sanal COM
     yönlendiricisinin, bağlı kalmak yerine çıkarılmış bir adaptörü görmesini sağlar.
3. **Uygula ve varsayılan olarak kaydet.**
4. **İstemciyi bağlayın** (`HOST` ser2netweb'in çalıştığı bilgisayardır):
   - pySerial, sürücüsüz:
     ```python
     import serial
     ser = serial.serial_for_url("rfc2217://HOST:4001", baudrate=19200, timeout=1)
     ser.write(b"hello")            # travels to the remote serial device
     print(ser.read(16))
     ser.baudrate = 115200          # applied on the remote port over RFC2217
     ```
   - Linux, `/dev/tty*` açan programlar için gerçek bir tty:
     ```bash
     sudo ttynvt -n ttyNVT0 -S HOST:4001     # rfc2217 mapping on HOST:4001 -> /dev/ttyNVT0
     ```
     Programı `/dev/ttyNVT0`'a yönlendirin ve kullanıcınıza ona bir seri porta verir gibi
     erişim verin.
   - Windows, gerçek bir `COMx`: com0com'un kurulumuyla bağlı bir çift oluşturun (örneğin
     `COM10` ↔ `CNCB0`), sonra hub4com'un klasöründe:
     ```bat
     com2tcp-rfc2217.bat \\.\CNCB0 HOST 4001
     ```
     Program `COM10`'u açar; baud hızı, parity, RTS ve DTR cihaza ulaşır.
   - Ticari sürücüler: eşlemenin portunu gösterin; COM portunu onlar oluşturur ve
     yönlendirmeyi yapar ([liste](../../VIRTUAL-COM.md#3-windows--a-real-comx-for-legacy-apps),
     İngilizce).

## Çalıştığını denetleyin

- pySerial'de `ser.baudrate = 115200` uzaktaki portta uygulanır. Portun alamadığı bir ayar
  mevcut ayarla yanıtlanır: pySerial `ValueError: remote rejected value` fırlatır, bağlantı
  açık kalır.
- Panoda eşlemenin **Gelen / Giden** sayaçları artar; **Geçmiş → Trafik geçmişi** RFC 2217
  istemcisinin oturumunu gösterir.
- Adaptörü çıkarıp yeniden takın: ser2netweb portu yeniden açarken istemci bağlı kalır ve
  yeniden açılan port istemcinin ayarlarını geri alır (eşleme cihaz yokken istemcilerin
  bağlantısını kesmiyorsa).

## Sınırlar

- **socat ile değil:** socat `raw` bir eşleme ister; `rfc2217` (ya da `telnet`) bir
  eşlemenin anlaşma baytları programa veri olarak ulaşır. com0com'un eski `com2tcp --telnet`
  aracı düz telnet konuşur: veri geçer ama programın ayarları porta hiç ulaşmaz.
- İstemci yalnızca gelen yönde, DCD, DTR ya da DSR akış denetimi ayarlayamaz: böyle bir
  istek mevcut ayarla yanıtlanır. Akış denetimi aynı anda tek moddur.
- com0com'un son sürümü 2018'dendir: Secure Boot açık bir Windows 10/11'de imzalı sürümü
  gerekebilir ya da test sertifikasına izin vermek gerekebilir.
- Raw TCP gibi, eşleme TLS kullanmıyorsa bağlantı şifresizdir: güvenilir bir ağda tutun ve
  izin verilen istemci IP'lerini sınırlayın.
- RTS/DTR'yi değiştirmek birçok kartı sıfırlar (ESP32, Arduino otomatik reset); geri yükleme
  seçeneği bu yüzden onlara dokunmaz.

## Başvuru

- İngilizce: [Sanal COM portları](../../VIRTUAL-COM.md) ·
  [Hangi protokol?](../../VIRTUAL-COM.md#which-protocol) ·
  [İki makineyi eşleştirmek](../../VIRTUAL-COM.md#pairing-two-machines-no-client-driver-at-all)
- [Özellikler: seri port ve ağ](../kilavuz/features.md#seri-port-ve-ağ) ·
  [Kullanım](../kilavuz/usage.md) · [Güvenlik](../kilavuz/security.md)
- [USB seri cihazı ağda paylaşma](share-serial-port.md)
