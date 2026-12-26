---
title: "Kullanım rehberi: kurulum, kullanım ve işletme"
description: "ser2netweb rehberi, her konu bir sayfada: kurulum, seri portları ve CAN hatlarını ağda paylaşma, web arayüzü, REST API, güvenlik ve güncellemeler."
---

**🌐 [Türkçe](index.md) · [English](../../user-guide/index.md)**

# ser2netweb rehberi

ser2netweb hakkında her şey, her konu bir sayfada: her özelliğin ayrıntısı, kurmanın ve çalıştırmanın
bütün yolları, web arayüzü, REST API, güvenlik, servis olarak çalıştırma ve tuttuğu
dosyalar. Kısa tanıtım [README](../../../README.tr.md)'dedir. `docs/tr/` altındaki konu
rehberleri daha derine iner: [İçindekiler](#içindekiler) her birini derinleştirdiği sayfanın
yanında verir.

## Amaç

Endüstriyel cihazlar, PLC'ler, ölçüm aletleri, GPS/modem, mikrodenetleyiciler ve
konsol portları çoğunlukla **seri (RS-232/485/USB-serial)** haberleşir. Bu cihazlara
ağdaki herhangi bir bilgisayardan erişmek için her seri portu bir **TCP/UDP uç
noktasına** köprülemek gerekir. `ser2netweb` bunu yapar ve tüm yönetimi **parola
korumalı bir web arayüzünden** sunar — komut satırı veya elle config dosyası
düzenlemeye gerek yok.

**Tipik kullanım senaryoları:**

- Bir sunucuya bağlı 10+ USB-serial cihazı ağdaki uygulamalara açmak
- SCADA / Modbus-RTU cihazlarını uzak istemcilere ulaştırmak (raw veya RFC2217)
- Cihaz konsollarına (switch, router, gömülü kart) ağdan erişim
- Bir yapay zekâ asistanının MCP ile cihazların gönderdiklerini okuması ya da seçtiğiniz
  laboratuvar kartlarında çalışması
- Uzak baud/parite değişimi gereken cihazlar için RFC2217
- İki seri portu birbirine köprüleme (serial↔serial)
- Laboratuvardaki bir CAN hattını (Kvaser Leaf v3 gibi bir USB-CAN adaptörünü)
  geliştiricilerin bilgisayarlarına açmak

## Buradan başlayın

ser2netweb'i ilk kez mi kullanıyorsunuz? Şunları sırayla okuyun:

1. [Kurulum & Çalıştırma](install.md): sisteminize uyan yolu seçin, kurun ve başlatın.
2. [Kullanım](usage.md): bir eşleme ekleyin, başlatın, panoda ve konsolda izleyin.
3. [Konsol komutları ve diziler](console.md): bir cihazla tarayıcıdan konuşun ve ona
   gönderdiğiniz komutları saklayın.
4. [Canlı ve varsayılan ayarlar](live-settings.md): bir değişiklik hemen çalışır;
   *Varsayılan olarak kaydet* onu yeniden başlatmadan sonra da korur.
5. [Güvenlik](security.md): web arayüzü ya da bir eşleme ağdan erişilebilir olmadan önce.
6. [Servis olarak çalıştırma](service.md): ser2netweb bilgisayarla birlikte başlasın.
7. [Güncellemeler](updates.md): yeni bir sürüm size nasıl ulaşır.

Sonra gerektikçe: [trafik geçmişi](traffic-history.md), [CAN hatları](can.md),
[REST API](rest-api.md), [LAN cluster](cluster.md),
[önyükleyici ortamı](bootloader.md), [yükseltmede](upgrading.md) neyin değiştiği ve adım
adım eksiksiz kurulumlar için [kullanım örnekleri](../use-cases/index.md). Bir şey
çalışmadığında: [Sorun giderme](troubleshooting.md).

## İçindekiler

Sayfalar ne yapmak istediğinize göre gruplanmıştır; bir konu rehberi (`docs/tr/` altında)
derinleştirdiği sayfanın ardından gelir.

### Başlarken

- [Özellikler](features.md): köprüler, protokoller, web arayüzü, izleme, bildirimler, hesaplar
- [Kullanım örnekleri](../use-cases/index.md): adım adım eksiksiz kurulumlar
    - [USB seri cihazı ağda paylaşma](../use-cases/share-serial-port.md)
    - [Sanal COM portları için RFC 2217 sunucusu](../use-cases/rfc2217-virtual-com.md)
    - [MQTT ile Modbus RTU↔TCP ağ geçidi](../use-cases/modbus-gateway-mqtt.md)
    - [Home Assistant'ta Modbus ve seri hatlar](../use-cases/home-assistant.md)
    - [Konsol sunucusu](../use-cases/console-server.md)
    - [Laboratuvar kartları: insanlar, yapay zekâ asistanları ve test düzenekleri](../use-cases/lab-boards-ai.md)
    - [Ethernet üzerinden CAN hattı](../use-cases/can-over-ethernet.md)
- [Sorun giderme](troubleshooting.md): sık sorunlara kısa yanıtlar — portlar, izinler, web
  arayüzü, giriş, CAN adaptörleri, güncellemeler, günlükler

### Kurulum ve platformlar

- [Kurulum & Çalıştırma](install.md): kurmanın her yolu, gereklilikler, ilk başlatma; ayrıntısı:
  [Docker](../DOCKER.md), [Windows](../WINDOWS.md),
  [Linux paket depoları](../PACKAGES.md), [Linux seri portları](../LINUX-SERIAL.md),
  [klasik ser2net'ten geçiş](../MIGRATING-FROM-SER2NET.md)
- [Servis olarak çalıştırma](service.md): systemd, Windows servisi, Docker, 1024 altı portlar

### Günlük kullanım

- [Kullanım](usage.md): web arayüzünde eşlemeler, konsol, Ayarlar, /metrics
- [Canlı ve varsayılan ayarlar](live-settings.md): değişiklik hemen çalışır; Varsayılan olarak kaydet onu korur
- [Konsol komutları ve diziler](console.md): kayıtlı komutlar, birçok eşlemede diziler, dosya
  gönderme, son çıktı, BREAK ve SysRq, DTR / RTS
- [Seri ve ağ hatlarının trafik geçmişi](line-history.md): bir eşlemenin kaydettikleri, sanal cihaz olarak oynatma
- [Trafik geçmişi](traffic-history.md): Geçmiş sekmesi, indirmeler, boyutlar, diğer düğümler
- [Trafik içeriği uyarıları](content-alerts.md): trafikteki bir metni ya da baytları bildiren kurallar
- [Microsoft 365 ile bildirim e-postası](alert-mail.md): posta kutusu parolası olmadan bildirim e-postaları
- [Değişiklik geçmişi](change-history.md): yapılandırmanın sürümleri, farklar, geri yükleme
- [CAN hatlarına genel bakış](can.md): ağda paylaşılan bir USB-CAN adaptörü; ayrıntısı:
  [CAN hatları: ayrıntılı rehber](../CAN.md) (hat kurulumu, geliştirici PC'leri için istemci,
  test sonuçları)
- [Önyükleyici ortamı](bootloader.md): bir kartın U-Boot ortamı, seri konsolu üzerinden (Önizleme)

### Entegrasyon

- [REST API](rest-api.md): /api/v1'de JSON, token'lar, örnekler
- [Yapay zekâ asistanları (MCP)](ai-assistants.md): bir asistan cihaz çıktısını okur, geçmişte arar
- [Laboratuvarda yapay zekâ asistanları](ai-lab.md): bir asistan, asistan token'ının haklarıyla
  seçilen hatlarda çalışır; kurulum, onay, devralma
- [Modbus ve MQTT: genel bakış](modbus-mqtt.md): ağ geçidi, Modbus noktaları, MQTT, Sparkplug B,
  Home Assistant;
  nokta nokta: [MQTT, Modbus, Sparkplug B: başvuru](../MODBUS-MQTT.md)
- [Arşiv hedefleri](archives.md): geçmiş başka yerde: klasör, SFTP, FTPS, SMB, WebDAV, S3
- [Komut satırı seçenekleri ve ortam değişkenleri](command-line.md): her seçenek ve ortam değişkeni
- Konu rehberleri: uzaktaki bir seri port için istemcide
  [sanal COM portları](../VIRTUAL-COM.md), Prometheus, Grafana ve RFC 5424 Syslog ile
  [izleme & Syslog](../MONITORING.md)

### Güvenlik ve işletme

- [Güvenlik](security.md): parolalar, TLS, roller, ağa açmadan önce; ayrıntısı:
  [LDAP / AD ve OIDC ile giriş](../SSO.md) ve kimin girebileceği, [reverse proxy](../REVERSE-PROXY.md)
- [LAN cluster](cluster.md): düğümler arası güven, kümeyi yükseltme
- [Güncellemeler](updates.md): sürüm denetimi, Kur, küme, Linux güncelleyicisi
- [Otomatik ve filo güncellemeleri](fleet-updates.md): otomatik yama kurulumu, güncelleme halkaları, birçok düğüm
- [Yükseltme](upgrading.md): ilk başlatmanın değiştirdikleri, REST API, web arayüzü, geri
  dönme, karışık sürümlü bir küme
- [Yapılandırma & durum dosyaları](configuration.md): veri klasörü, config.json, yedekler,
  günlükler, gizli bilgiler; bunların hangilerinin [kişisel veri](../PRIVACY.md) olduğu
- [Lisans](license.md): AGPL-3.0 ya da ticari, testler

### Paketleyiciler için

- Konu rehberleri: [bir dağıtım için paketleme](../maintainers/PACKAGING.md),
  Windows'un çalıştırılabilir dosyası için [kod imzalama](../maintainers/SIGNING.md)

## Ekran Görüntüleri

**Pano — özet, canlı durumlarıyla eşlemeler, arama ve toplu işlemler, LAN cluster paneli:**

![Pano](../../screenshots/tr/02-dashboard.png)

**LAN cluster — tüm düğümlerin eşlemeleri tek tabloda; düğüm sağlığı + uzaktan başlat/durdur:**

![Cluster](../../screenshots/tr/06-cluster.png)

**CAN hattı — canlı trace, hata sayaçları ve hat yükü; kimlikler, sinyaller, teşhis ve bit zamanlaması Canlı, Kayıtlar, Gönderim ve Kurulum diye gruplanmış sekmelerde:**

![CAN hattı](../../screenshots/tr/can-02-trace.png)

| Eşleme ekleme (önce temel ayarlar, diğerleri katlanmış bölümlerde) | Tarayıcı-içi seri konsol, hex görünümü |
|---|---|
| ![Eşleme formu](../../screenshots/tr/03-add-mapping.png) | ![Konsol](../../screenshots/tr/05-console.png) |

| Ayarlar → Bildirimler | Giriş |
|---|---|
| ![Ayarlar](../../screenshots/tr/04-settings.png) | ![Giriş](../../screenshots/tr/01-login.png) |
