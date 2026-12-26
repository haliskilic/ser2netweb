---
title: "MQTT ile Modbus RTU↔TCP ağ geçidi"
description: "Modbus RTU hattını ser2netweb ile birden çok master için Modbus/TCP ağ geçidine çevirin; sorgulanan register'ları MQTT'ye ya da Sparkplug B olarak yayımlayın."
---

**🌐 [Türkçe](modbus-gateway-mqtt.md) · [English](../../use-cases/modbus-gateway-mqtt.md)**

# MQTT ile Modbus RTU↔TCP ağ geçidi

Amaç: Modbus/TCP master'lar tek bir seri hattaki RTU slave'lere ser2netweb üzerinden ulaşır;
aynı ağ geçidi seçilen register'ları sorgular ve bir MQTT broker'ına yayımlar.

## Gerekenler

- RTU hattının RS-485 / RS-232 adaptörünün bağlı olduğu bilgisayarda kurulu ve web arayüzü
  açık bir ser2netweb (bkz. [USB seri cihazı ağda paylaşma](share-serial-port.md), 1–2.
  adımlar).
- Hattın seri ayarları (örneğin 19200 baud, çift parite) ile slave'lerin birim adresleri ve
  register'ları.
- MQTT için: bir broker (host, port, kullanıcı adı ve parola, mümkünse TLS). MQTT
  `paho-mqtt` paketini ister; standalone çalıştırılabilir dosyalar (dolayısıyla Linux
  paketleri) ve Docker imajı onu içerir; pip / pipx: `mqtt` ekstrası.
- Raspberry Pi 3/4: mini UART'ta parite yoktur, Modbus RTU 8E1 için PL011 gerekir
  ([Raspberry Pi](../LINUX-SERIAL.md#raspberry-pi)).

## Adımlar

1. **Ağ geçidini ekleyin:** **Eşleme ekle**, **Seri ↔ Ağ**, seri port ve hattın
   ayarları, ağ modu `server`, protokol **`modbus`**, bir TCP portu. Modbus/TCP'nin alışılmış
   portu 502, 1024'ün altındadır: Linux'ta `CAP_NET_BIND_SERVICE` yetkisini ister
   ([1024 altı portlar](../kilavuz/service.md#1024-altı-portlar)); ya da `1502` gibi bir port
   kullanın.
2. **Veri işleme:** **Yanıt süresi (sn)** (varsayılan 1 sn, 0,01–60 sn; istek hatta
   gittiğinde başlar). İsteğe bağlı **Birim yönlendirme**: `255=1, 0=1`, bir master'ın birim
   255 ve birim 0 isteklerini RTU birimi 1'e gönderir. Hatta birden çok slave ya da master
   varsa [Ağ geçidi ayarları](../MODBUS-MQTT.md#ağ-geçidi-ayarları) bölümüne de bakın: kapalı
   bir slave için ara verme, öne geçen istekler, TCP üzerinden RTU konuşan master'lar ve aynı
   register'ları okuyan master'lara bellekten verilen yanıtlar.
3. **Master'lar** (**İstemciler ve erişim**): **İzin verilen istemci IP’leri**; **En fazla
   bağlantı** (varsayılan 1: master sayısına ayarlayın, fazlasının bağlantısı hemen
   kesilir); **Salt okunur** okuma olmayan her isteği hatta koymadan `0x01` istisnasıyla
   yanıtlar.
4. **Sorgu noktaları** (edge modu, **Modbus register okuma → MQTT**): formdaki noktalar
   JSON'u ya da **Noktaları alanlarla düzenle**. Örneğin:
   ```json
   [
     {"name": "temperature", "unit": 1, "fn": 4, "address": 0, "dtype": "float32", "word_order": "CDAB"},
     {"name": "setpoint",    "unit": 2, "fn": 3, "address": 10, "dtype": "int16", "scale": 0.1,
      "writable": true, "min": 5, "max": 80}
   ]
   ```
   `address` hattaki gibi 0 tabanlıdır (register 40001, `"fn": 3, "address": 0`'dır).
5. **MQTT yayınlama:** broker, TLS ve kimlik bilgileri, bir **Ana topic** (örneğin
   `plant/line3`), QoS, **Değer biçimi** (`text` ya da `json`) ve isteğe bağlı olarak **Her unit'in
   durumunu `<topic>/unit<N>/status`'a yayınla**. Bunun yerine Sparkplug B için **Yük biçimi** *Sparkplug B
   (edge düğümü)*, bir **Sparkplug grup ID'si** (varsayılan `ser2net`) ve **Sparkplug edge
   düğüm ID'si**.
6. **Oluştur ve varsayılan olarak kaydet.** Ardından çalışan ağ geçidinin düzenleme
   formunda **Bu noktaları şimdi oku**, noktaları yazıldığı gibi, kaydetmeden ve
   yayımlamadan okur.

Aynı ağ geçidi tek bir REST API çağrısıyla (`$TOKEN`: bir REST API token'ı):

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  http://ser2netweb.example.com:8080/api/v1/mappings -d '{
  "name": "line-3-plc",
  "serial": {"port": "/dev/ttyUSB0", "baudrate": 19200, "parity": "E"},
  "network": {"mode": "server", "protocol": "modbus", "bind_ip": "0.0.0.0", "port": 1502,
              "max_connections": 4},
  "options": {"modbus_response_timeout_s": 0.5, "modbus_unit_map": {"255": 1}},
  "mqtt": {"enabled": true, "host": "broker.example.com", "port": 8883, "tls": true,
           "username": "line3", "password": "change-me", "base_topic": "plant/line3",
           "qos": 1, "value_format": "json", "unit_status": true},
  "modbus_poll": {"interval_s": 5, "points": [
    {"name": "temperature", "unit": 1, "fn": 4, "address": 0, "dtype": "float32"},
    {"name": "setpoint", "unit": 1, "fn": 3, "address": 10, "dtype": "int16",
     "scale": 0.1, "writable": true, "min": 5, "max": 80}]}
}'
```

## Çalıştığını denetleyin

- Bir master ağ geçidinin portundan okur. Yanıt süresi içinde yanıt vermeyen slave `0x0B`
  (gateway timeout) istisnası verir; seri port yokken master'lar hemen `0x0A` alır.
- Hangi slave sorun çıkarıyor: satırın **Geçmiş** panelindeki **Modbus** sekmesi
  ([Unit başına istatistikler](../MODBUS-MQTT.md#unit-başına-istatistikler)).
- Broker'da: `<topic>/status` `online` okur, `<topic>/<point>` her sorguda değeri taşır,
  `<topic>/unit<N>/status` her birimin `online` / `offline` durumunu. Sparkplug B: bir
  NBIRTH, birim başına bir DBIRTH, sonra DDATA.
- Bir yazma: `<topic>/setpoint/set`'e bir değer yayımlayın; yanıt
  `<topic>/setpoint/set/result`'a gelir (`ok` ya da `error: …`).
- Broker bağlantısı yoksa panoda nedeniyle birlikte **⚠ MQTT: … ile bağlantı yok** görünür;
  `GET /api/v1/status` her noktanın son değerini ve son okumasının neden başarısız olduğunu
  verir.

## Sınırlar

- Eşleme başına tek broker, store and forward yok: broker (ya da Sparkplug primary host)
  yokken hiçbir şey tutulmaz ve bu arada yayımlanan bir komut sonradan iletilmez.
- Düz değerler değişsin değişmesin her sorguda yayımlanır; yalnızca Sparkplug B değişiklikte
  raporlar.
- `min`, `max`, `allowed` ve `pulse_ms` yalnızca MQTT yazmalarını sınırlar, Modbus/TCP
  master'larını değil. Metinler ve register bitleri salt okunurdur; bir yazma bir aralığa
  değil, tek bir noktaya gider.
- Kimin yazabileceğine broker karar verir: `<topic>/+/set`'e ve düğümün NCMD / DCMD
  topic'lerine yalnızca güvenilir istemciler yayımlasın; TLS ve kullanıcı adı kullanın.
- Güvenli değer yalnızca ser2netweb çalışırken yazılır: ağ geçidinin kendisi yokken de
  güvenli duruma geçmesi gereken çıkışlar için bir heartbeat register'ı ve PLC'nin kendi
  watchdog'unu kullanın.
- Yeniden deneme eklenmez: yanıt vermeyi bırakan bir birim her döngüde tek noktayla
  sorgulanır. Master'ların ona giden istekleri ise, [yanıt vermeyen unit'ler için
  ara](../MODBUS-MQTT.md#yanıt-vermeyen-unitler) ayarlanmadıkça, hattı yine her seferinde
  yanıt süresi kadar tutar.

## Başvuru

- [Noktalar Home Assistant'ta](home-assistant.md)
- [Modbus ve MQTT](../kilavuz/modbus-mqtt.md) · [MQTT, Modbus, Sparkplug B](../MODBUS-MQTT.md)
  ([Modbus noktaları](../MODBUS-MQTT.md#modbus-noktaları), [Yazmalar](../MODBUS-MQTT.md#yazmalar),
  [Sparkplug B](../MODBUS-MQTT.md#sparkplug-b), [Sınırlar](../MODBUS-MQTT.md#sınırlar))
- [REST API](../kilavuz/rest-api.md) · [Güvenlik](../kilavuz/security.md) ·
  [Servis olarak çalıştırma](../kilavuz/service.md#1024-altı-portlar)
