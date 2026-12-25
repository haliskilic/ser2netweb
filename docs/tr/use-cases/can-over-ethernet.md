---
title: "Ethernet üzerinden CAN hattı: USB-CAN adaptörü"
description: "Linux (SocketCAN) ya da Windows (Kvaser CANlib) bilgisayardaki USB-CAN adaptörünü ser2netweb ile ağda paylaşın: hat sayfası, istemci, python-can, socketcand."
---

**🌐 [Türkçe](can-over-ethernet.md) · [English](../../use-cases/can-over-ethernet.md)**

# Ethernet üzerinden CAN hattı

Amaç: bir bilgisayara takılı USB-CAN adaptörü, başka PC'lerdeki kişilerin ağ üzerinden
kullandığı bir CAN hattı olur — tarayıcıda, `ser2netweb-can` istemcisiyle, python-can'den ya
da standart ağ servisleriyle.

## Gerekenler

- Adaptörün bağlı olduğu bilgisayarda kurulu ve web arayüzü açık bir ser2netweb ve bir
  yönetici hesabı (hatları yalnızca yöneticiler oluşturur).
- **Linux:** `ip -details link show`'un `can0`, `can1`, … olarak listelediği bir SocketCAN
  adaptörü. Kvaser Leaf v3, çekirdeğin `kvaser_usb` sürücüsünü Linux 6.9'dan itibaren ister
  (Ubuntu 24.04: HWE çekirdeği). Bit hızını ancak root yetkisiyle çalışan bir şey
  değiştirebilir: isteğe bağlı root yardımcısı ya da systemd-networkd
  ([Linux'ta bit hızı](../CAN.md#linuxta-bit-hızı)). İkisi de yoksa
  ser2netweb adaptörü, sistemde nasıl ayarlandıysa öyle kullanır.
- **Windows:** Kvaser Drivers for Windows (CANlib). python-can, Windows çalıştırılabilir
  dosyasının içindedir (winget, Scoop, Chocolatey de); pip kurulumu `ser2netweb[can]` ister.
- Geliştirici PC'de: istemci için Python 3.9 ya da daha yenisi.

## Adımlar

1. **Hattı ekleyin:** **CAN → CAN hattı ekle**. *Bu bilgisayardaki adaptörler* altında
   adaptörü seçin (**USB seri numarası**, arayüzün adı ne olursa olsun aynı adaptörü bulur),
   bit hızını, **Klasik CAN** ya da **CAN FD**'yi.
2. **Dinle ya da hatta katıl — birini seçin:** **Sadece dinle** (hiç onay vermez, hiç göndermez; her hatta
   güvenlidir) ya da **Hatta katıl** (aldığı her çerçeveyi onaylar; gönderme açıkken
   gönderebilir). Tek hedefli bir test düzeneğinde hedefin çerçevelerini yalnızca *Hatta
   katıl* onaylatır.
3. **Gönderme** (varsayılan olarak kapalı): **Çerçeve gönderilebilir**, **Gönderilebilecek
   kimlikler** (`100-1FF, 7DF, 18DA0000x-18DAFFFFx`; boş: hepsi) ve istemci başına bir hız
   sınırı.
4. **Oluştur ve varsayılan olarak kaydet** (bir hattın değişiklikleri varsayılan olarak
   kaydedilene kadar canlıdır).
5. **PC için bir token oluşturun:** **Ayarlar → Erişim token'ları** (bir kez gösterilir).
   Token sizin adınıza, en fazla sizin rolünüzle çalışır: *viewer* token'ı izler, göndermek
   *operator* ister.
6. **Geliştirici PC'de** (`lab-can` hattın adıdır; URL, tarayıcının gösterdiği web arayüzü
   adresidir):
   ```bash
   pip install "ser2netweb-can[python-can]"
   export SER2NETWEB_URL=https://lab-pc:8080 SER2NETWEB_TOKEN=s2n_...
   ser2netweb-can buses                                  # sunucudaki hatlar
   ser2netweb-can dump lab-can --filter 7E8:7F8          # candump -L satırları; JSON için --format json
   ser2netweb-can send lab-can 123#DEADBEEF 18DAF110#0201050000000000
   ```
   python-can'den:
   ```python
   import can
   bus = can.Bus(interface="ser2netweb", channel="lab-can")   # url ve token: yukarıdaki değişkenlerden
   ```
   Linux'ta can-utils ve diğer SocketCAN programları için hattı yerel bir vcan'a yansıtın:
   ```bash
   sudo modprobe vcan
   sudo ip link add vcan0 type vcan && sudo ip link set vcan0 mtu 72 up    # mtu 72: CAN FD
   ser2netweb-can attach lab-can --vcan vcan0
   candump -e vcan0            # hat, hata çerçeveleriyle birlikte
   ```
7. İsteğe bağlı, var olan araçlar için: hattın **Ağ servisleri**, her biri açılana kadar
   kapalı — socketcand (TCP 29536), SLCAN (TCP 3333), cannelloni (UDP ve/veya TCP 20000) ve
   pcapng.

## Çalıştığını denetleyin

- Hattın sayfası canlı trace'i, hata durumunu ve sayaçlarını, hat yükünü ve saniyedeki
  çerçeve sayısını gösterir; **Teşhis** sekmesi (**Kurulum** altında) gördüğünü sade bir
  dille söyler (örneğin kimsenin onaylamadığı yalnız bir hedef).
- `ser2netweb-can status lab-can` PC'den yanıt verir.
- Gönderilemeyen bir çerçeve reddedilir ve nedeni bildirilir: `listen-only`, `tx-disabled`,
  `id-not-allowed`, `locked`, `rate-limit`, … .

## Sınırlar

- **Paylaşımlı mod yerel bir adaptör değildir:** yalnızca fiziksel kanal açan üretici
  araçları, J2534 ve RP1210 onunla çalışmaz; bir aracın kendi zamanlayıcıları ağın
  dalgalanmasını alır (sunucudaki periyodik çerçeveler almaz). Adaptörün kendisini USB/IP ile
  ödünç vermek (özel mod) deneyseldir ve Linux bir sunucu ister.
- **Ağ servislerinin parolası yoktur:** varsayılan olarak 127.0.0.1'de dinlerler; orada
  tutun (bir SSH tüneli) ya da istemci adreslerini belirtin. Düz `http://` üzerinden giden
  bir token okunabilir: güvenmediğiniz bir ağda HTTPS kullanın.
- python-can'in `socketcand` arayüzü yalnızca klasik CAN'dir.
- Donanımda henüz denenmedi: 1 Mbit/s'de tam yük (test düzeneği Linux'tan saniyede
  yaklaşık 3300, Windows'ta CANlib üzerinden yaklaşık 450 çerçeveye ulaştı; ikisi de tek
  başına gönderen istemci için 3.12.0'da gelen grup gönderiminden önce: [CANlib üzerinden
  gönderme hızı](../CAN.md#kvaser-leaf-v3-uygulamada)).
- Windows bir host, ağ servisleri için bir güvenlik duvarı kuralı ister.

## Başvuru

- [CAN hatları (rehber)](../kilavuz/can.md) · [CAN hatları (ayrıntılı rehber)](../CAN.md):
  [Gereklilikler](../CAN.md#gereklilikler), [Hat kurulumu](../CAN.md#hat-kurulumu),
  [Paylaşımlı ve özel mod](../CAN.md#geliştirici-pclerinden-paylaşımlı-ve-özel-mod),
  [Erişim token'ları](../CAN.md#erişim-tokenları), [İstemci tarifleri](../CAN.md#istemci-tarifleri),
  [Ağ servisleri](../CAN.md#ağ-servisleri), [Sorun giderme](../CAN.md#sorun-giderme)
- [Canlı ve varsayılan ayarlar](../kilavuz/live-settings.md) ·
  [Trafik geçmişi](../kilavuz/traffic-history.md) · [Windows](../WINDOWS.md#can-hatları)
