---
title: "Home Assistant'ta Modbus cihazları ve seri hatlar"
description: "ser2netweb bir Modbus ağ geçidinin noktalarını, unit'lerini ve seri hatları MQTT keşfiyle Home Assistant'a tanıtır: kurulum, birimler ve sınıflar, kaldırma, sınırlar."
---

**🌐 [Türkçe](home-assistant.md) · [English](../../use-cases/home-assistant.md)**

# Home Assistant'ta Modbus cihazları ve seri hatlar

Amaç: bir Modbus ağ geçidinin noktaları (ya da bir seri cihazın satırları) Home Assistant'ta
kendiliğinden, doğru sınırlarla sensör, anahtar ve sayı olarak görünür; cihaz ya da ser2netweb
gidince *kullanılamıyor* olur. Home Assistant'ta YAML yazmak gerekmez.

## Gerekenler

- ser2netweb 3.13.0 ya da sonrası ve bir MQTT broker'ına **düz** biçimde yayın yapan bir
  eşleme: [okuma noktaları olan bir Modbus ağ geçidi](modbus-gateway-mqtt.md) ya da bir seri hat.
- Aynı broker'a bağlı [MQTT entegrasyonu](https://www.home-assistant.io/integrations/mqtt/) ile
  Home Assistant; keşif (discovery) açık (varsayılanı) ve sürümü cihaz keşif mesajlarını
  (`homeassistant/device/…`) tanıyor olmalı.
- Varsa broker'ın erişim kuralları: eşlemenin kullanıcısı `homeassistant/device/#` altına
  yayın yapabilmeli ve `homeassistant/status`'u okuyabilmeli; Home Assistant'ınki `<topic>/#`'ı
  okuyabilmeli ve `<topic>/+/set`'e yayın yapabilmeli.

## Adımlar

1. Eşleme formunda, **MQTT yayınlama** altında **Home Assistant'a tanıt**'ı işaretleyin. Orada
   değiştirilmediyse **Keşif öneki** `homeassistant` kalsın.
2. Her Modbus noktasına Home Assistant'ın bilemeyeceklerini ekleyin: **Noktaları alanlarla
   düzenle** ile ya da noktalar JSON'unda:
   ```json
   [
     {"name": "temperature", "unit": 1, "fn": 4, "address": 0, "dtype": "float32",
      "unit_of_measurement": "°C", "device_class": "temperature", "state_class": "measurement"},
     {"name": "energy", "unit": 1, "fn": 3, "address": 100, "dtype": "uint32", "scale": 0.01,
      "unit_of_measurement": "kWh", "device_class": "energy", "state_class": "total_increasing"},
     {"name": "setpoint", "unit": 2, "fn": 3, "address": 10, "dtype": "int16", "scale": 0.1,
      "writable": true, "min": 5, "max": 80, "unit_of_measurement": "°C"},
     {"name": "pump", "unit": 2, "fn": 1, "address": 0, "dtype": "bool", "writable": true}
   ]
   ```
   Anahtarlar isteğe bağlıdır. Birimi ya da durum sınıfı olan bir sensörün grafiği, durum
   sınıfı olanın uzun süreli istatistikleri olur; değerler Home Assistant'ın
   [cihaz sınıfları](https://www.home-assistant.io/integrations/sensor/#device-class) ve durum
   sınıflarıdır.
3. Eşlemeyi **Uygula** ile çalıştırın. Home Assistant'ta *Ayarlar → Cihazlar ve hizmetler →
   MQTT*, eşleme için bir cihaz ve her Modbus unit'i için bir cihaz listeler.

## Neler görünür

| ser2netweb'de | Home Assistant'ta |
|---|---|
| eşleme | *Bağlantı* sensörü olan bir cihaz: eşleme çalışıyor ve broker'a bağlı |
| bir seri hat (Modbus değil) | 255 karakterde kesilen bir *Last line* sensörü |
| noktaları olan bir Modbus unit'i | *Bağlantı* sensörü olan bir cihaz: unit okumalara yanıt veriyor |
| bir register | bir sensör |
| bir coil, bir discrete input, bir register'ın `bit`'i | bir ikili sensör |
| yazılabilir bir coil | bir anahtar |
| yazılabilir bir register | `min` ile `max` (yoksa tipinin aralığı) arasında bir sayı; `allowed` ile (en çok 50 değer) bir seçim listesi |

**Salt okunur** bir eşlemede yazılabilir noktalar sensör olur. Yalnızca yazılan bir noktanın
(`"poll": false`) durumu bilinmeyen bir anahtarı ya da sayısı olur. Noktaların sınırları,
retained değerler ve QoS eskisi gibi çalışır.

## Çalıştığını denetleme

- Eşlemenin log'u `Home Assistant discovery: 3 device(s) with 7 entities published under
  homeassistant/` der.
- Bir unit'i çıkarın: yanıtsız 3 okumadan sonra *Bağlantı* sensörü bağlantının kesildiğini
  gösterir, noktaları kullanılamaz olur. Eşlemeyi durdurun: hepsi kullanılamaz olur.
- Home Assistant'ta bir anahtara basın: broker'da `<topic>/<point>/set/result` `ok` ya da
  yazmanın neden reddedildiğini söyler.

## Geri alma

**Home Assistant'a tanıt** kutusunun işaretini kaldırın (ya da eşlemeyi silin, MQTT'sini
kapatın, başka bir broker'a taşıyın): cihazlar Home Assistant'tan çıkar. Kaldırdığınız bir nokta
ya da unit tek başına gider; **adı değişen** bir nokta yeni bir varlıktır, adı değişen bir
eşleme yalnızca yeni adını alır.

O anda broker'ın bağlı olması gerekir. Değilse, bu ser2netweb'in bir eşlemesi o broker'a yeniden
bağlandığında cihazlar geri alınır; böyle bir eşleme kalmadıysa ya da eşleme, eski broker yokken
başka bir broker'a taşındıysa `homeassistant/device/`
altındaki retained mesajları kendiniz silin (her birine boş bir retained mesaj yayımlayın).
ser2netweb 3.12 ya da öncesine dönmeden önce kutunun işaretini kaldırın: o sürümler arkalarını
toplamaz.

## Sınırlar

- Home Assistant'ı kullanabilen herkes anahtarlarına basabilir: orada yazılabilir olan bir
  nokta hatta da yazılabilirdir. Yazılmaması gerekenler için `writable`'ı koymayın ya da
  **Salt okunur**'u kullanın.
- Sparkplug B ile ve CAN hatları için yoktur.
- Adında satır sonu ya da başka bir denetim karakteri olan bir nokta dışarıda bırakılır (log adını
  yazar): Home Assistant bunları topic'te kabul etmez.
- Unit'lerin `<topic>/unit<N>/status` altındaki durumları retained'dır. Yalnızca Home Assistant için
  yayımlananlar, broker o anda bağlıysa cihazlarla birlikte silinir; **Her unit'in durumunu
  yayınla** ile eskisi gibi kalırlar.
- Keşif mesajları retained'dır; broker'a her bağlantıdan sonra ve `homeassistant/status`
  `online` dediğinde, 1 ile 5 saniye sonra, yeniden gönderilir. Home Assistant'ın açılış (birth)
  mesajı başka bir topic'e taşındıysa yalnızca ilki geçerlidir.
- Retained olmayan değerler, Home Assistant yeniden başlayınca bir sonraki okumaya kadar
  *bilinmiyor* görünür; **Verileri retained yayınla** bunu önler.
- Home Assistant'ın tanımadığı ya da ölçü birimiyle uyuşmayan bir `device_class`, varlığı
  dışarıda bırakmasına ya da uyarmasına yol açar: onun log'una bakın.

## Başvuru

- [MQTT, Modbus, Sparkplug B](../MODBUS-MQTT.md#home-assistant) · [MQTT ile Modbus ağ geçidi](modbus-gateway-mqtt.md) ·
  [Yapılandırma & durum dosyaları](../kilavuz/configuration.md)
