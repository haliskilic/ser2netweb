---
title: "Kullanım örnekleri: adım adım eksiksiz kurulumlar"
description: "Adım adım ser2netweb kurulumları: USB seri cihaz paylaşma, RFC 2217 sunucusu, Modbus ağ geçidi, Home Assistant, konsol sunucusu, laboratuvar kartları, CAN."
---

**🌐 [Türkçe](index.md) · [English](../../use-cases/index.md)**

# Kullanım örnekleri

Gerekenlerden çalıştığının denetimine kadar eksiksiz kurulumlar; her birinin sınırları ve
[rehbere](../kilavuz/index.md) bağlantıları ile.

- [USB seri cihazı ağda paylaşma](share-serial-port.md): bir Windows ya da Linux
  bilgisayarın USB-seri adaptörüne bağlı cihaz, diğer bilgisayarlar için bir TCP portu olur.
- [Sanal COM portları için RFC 2217 sunucusu](rfc2217-virtual-com.md): uzak bir program yerel
  bir COM portu ya da tty açar; baud hızı, parite, RTS ve DTR cihaza ulaşır.
- [MQTT ile Modbus RTU↔TCP ağ geçidi](modbus-gateway-mqtt.md): tek RTU hattında birden çok
  master; sorgulanan register'lar MQTT'ye ya da Sparkplug B edge düğümü olarak
  yayımlanır.
- [Home Assistant'ta Modbus cihazları ve seri hatlar](home-assistant.md): noktalar, unit'ler ve
  satırlar MQTT keşfiyle tanıtılır; sensör, anahtar ve sayı olarak görünür.
- [Ağ cihazları ve kartlar için konsol sunucusu](console-server.md): switch, router ve
  kartların seri konsolları telnet ile ve tarayıcıda: son çıktı, kart sıfırlama, BREAK ve
  geçmiş.
- [Laboratuvar kartları: insanlar, yapay zekâ asistanları ve test düzenekleri](lab-boards-ai.md):
  asistan ona seçtiğiniz kartlarda çalışır, test düzeneği kayıtlı bir testi yineler, bir insan
  istediği an devralır.
- [Ethernet üzerinden CAN hattı](can-over-ethernet.md): bir USB-CAN adaptörü geliştiricilerin
  PC'leriyle tarayıcı, bir istemci, python-can ya da socketcand üzerinden paylaşılır.
