---
title: "CAN hatlarına genel bakış: USB-CAN adaptörleri ağda"
description: "Bir USB-CAN adaptörü (Linux'ta SocketCAN, Windows'ta Kvaser CANlib) ağda bir CAN hattı olarak paylaşılır: canlı trace, gönderme, bit zamanlaması, DBC, kayıtlar."
---

**🌐 [Türkçe](can.md) · [English](../../user-guide/can.md)**

# CAN hatlarına genel bakış

Bu sayfa CAN hatlarına genel bakıştır: ser2netweb'in çalıştığı bilgisayardaki bir USB-CAN adaptörü ağda paylaşılır. Hat kurulumu, geliştirici PC'leri için istemci, ağ protokolleri ve test sonuçları ayrıntılı rehberdedir: [CAN buses in depth](../../CAN.md) (İngilizce).

ser2netweb'i çalıştıran bilgisayara takılı bir USB-CAN adaptörü (Linux'ta bir Kvaser Leaf v3
ya da başka bir SocketCAN adaptörü; Windows'ta CANlib üzerinden bir Kvaser ya da python-can'in
tanıdığı başka bir adaptör) ağa bir **CAN hattı** olarak açılabilir: üst çubukta **CAN**. Her
hattın bir sayfası var: canlı trace, kimlikler ve periyotları, gönderme (tek ve periyodik
çerçeveler, gönderme ve ayar kilitleri), bit zamanlamasını canlı değiştirme, istemciler, bu
bilgisayarın CAN sağlık raporuyla birlikte sade bir dille teşhis, bit zamanlaması
hesaplayıcısı, sürücü test araçları, rest-bus simülasyonuyla DBC sinyalleri, alarmlar,
MQTT / Sparkplug B, kayıtlar (bir çerçeve, hata, hat durumu, sinyal ya da seri konsoldaki
bir metinle, öncesindeki saniyelerle başlayan yakalamalar; son çerçeveler bir kayıt dosyası
olarak; sürekli iz kaydı), bir kayıt dosyasını hatta yeniden oynatma, CAN hatlarıyla seri
konsolları çapraz tetikleyicilerle birlikte gösteren bir zaman çizelgesi, hattın trafik
geçmişi ve günlüğü (**Günlük** sekmesi, 3.8.0); sekmeler **Canlı**, **Kayıtlar**,
**Gönderim** ve **Kurulum** diye gruplanmıştır (3.10.0). Bir admin hat eklemeden hiçbir şey
çalışmaz; gönderme ve ağ servisleri
açılana kadar kapalıdır. Form, adaptörün **sadece dinleyeceğini** (hiçbir çerçeveyi
onaylamaz) mi yoksa **hatta katılacağını** mı açıkça sorar: tek hedefli bir test
tezgâhında, hedefin çerçevelerinin onaylanıp onaylanmayacağını bu seçim belirler. Form,
bir eşlemeninki gibi temel ayarlarla başlar (ad, adaptör, bit zamanlaması, *Dinle ya da hatta katıl*);
geri kalanı katlanmış bölümlerdedir — **Gönderme**, **Ağ servisleri**, **Ödünç**,
**Sinyaller**, **Alarmlar**, **MQTT**, **Kayıt** —; her birinde ayarlarından kaçının yeni
bir hattınkinden farklı olduğunu gösteren, *2 değişiklik* gibi bir etiket vardır (3.11.0). Bir
hattın değişiklikleri (formu, başlatma ve durdurma, sayfasında ayarlanan adaptör ayarları)
varsayılan olarak kaydedilene kadar bir eşlemeninki gibi canlıdır
([Canlı ve varsayılan ayarlar](live-settings.md)).

Her eşleme gibi her hat da bir **trafik geçmişi** tutar (varsayılan 100 MB): taşıdığı her
çerçeve, bir oturumun gönderdiği her çerçeve ve sonucu (gönderildi, reddedildi, süresi
doldu, başarısız), hattı kimlerin kullandığı (kullanıcısı, adresi, giren ve çıkan
çerçeveleriyle oturumlar) ve hatta ne olduğu (hat durumu ve bus-off, ayarlanan bit
zamanlaması, kilitler, ödünç vermeler, oynatmalar ve diğer işler, canlı değişiklikler,
başlatma ve durdurma; her biri kimin yaptığıyla). Tutamadığı çerçeveler sessizce düşmez,
boşluk olarak sayılır. Geçmişin bir zaman aralığı ya da tek bir oturumu, bir kaydın
oynatılmasıyla aynı oynatma, gönderim kuralları ve kilitlerle, operatör olarak **hatta
yeniden oynatılabilir** (Oynatma sekmesinde *Geçmişten oynat…*):
[`docs/CAN.md`](../../CAN.md#traffic-history) (İngilizce).

**Liste** (üst çubukta **CAN**) her hattı panodaki bir eşleme gibi bir satırda gösterir
(3.11.0): satırda **Başlat** ya da **Durdur** (operatörler) ve **Aç**, bir de **Diğer**:
**Yeniden başlat** (operatörler), **Düzenle**, **Varsayılan olarak kaydet** ile
**Varsayılana dön** (canlı değişikliği olan bir hatta) ve ayrı duran **Sil**'i (yöneticiler)
içeren bir menü. Salt okunur kullanıcılar (viewer) yalnızca **Aç**'ı görür. Klavyeden Enter, Boşluk ya da ↓
menüyü açar, ↑ ↓ Home End menüde gezinir, Escape kapatır.

Geliştirici bilgisayarları hatta **paylaşımlı modda** (aynı anda birçok kişi; roller,
kilitler ve denetim kaydıyla) tarayıcıdan, **`ser2netweb-can`** istemcisiyle ya da mevcut
araçlar için socketcand, SLCAN, cannelloni ve pcapng servisleriyle ulaşır. İstemcide bir
komut (candump gibi `dump`, cansend gibi `send`, `| wireshark -k -i -` için `pcap`, bit
hızı, kilitler), bir python-can arayüzü (`can.Bus(interface="ser2netweb", ...)`: Zephyr'in
twister'ı ve `west flash --runner canopen`, pytest, canopen, udsoncan) ve yerel bir `vcan`'e
(Linux: can-utils, Wireshark, ISO-TP) ya da bir Kvaser sanal kanalına (Windows: CanKing)
köprüler var.
**Özel modda** (deneysel, Linux sunucu) bir operatör USB adaptörün kendisini USB/IP
üzerinden bir süreliğine tek bir bilgisayara ödünç verir (Linux'ta `usbip`, Windows'ta
usbip-win2); oradaki üretici araçları adaptörü o bilgisayara takılıymış gibi kullanır.

İstemci **MIT lisanslı** ayrı bir pakettir:
[`clients/ser2netweb-can`](../../../clients/ser2netweb-can/README.md) (Python 3.9+, yalnızca
`websockets` gerekir; README'si İngilizce; PyPI'den:
`pip install "ser2netweb-can[python-can]"`, bir checkout'tan:
`pip install "./clients/ser2netweb-can[python-can]"`). Böylece her test yazılımı onu içe
aktarabilir. Leaf v3 için Linux 6.9 ya da sonrası gerekir; bir SocketCAN arayüzünün bit
hızını değiştirmek için isteğe bağlı root yardımcısı `ser2netweb-helper.service` (ya da
systemd-networkd) gerekir. Gereklilikler, kurulum, iki mod ve her birinin neyi yapıp neyi
yapamadığı, istemci tarifleri, adım adım ödünç verme ve sorun giderme:
**[`docs/CAN.md`](../../CAN.md)** (İngilizce). Biri Linux'ta, biri Windows'ta iki Kvaser Leaf v3
aynı hatta denendi: 10 kbit/s'ten 1 Mbit/s'e klasik CAN ve 1 Mbit/s / 8 Mbit/s'e kadar CAN FD
([gösterdikleri](../../CAN.md#the-kvaser-leaf-v3-in-practice)).

---

**Sonraki:** [Trafik geçmişi](traffic-history.md) · **İlgili:** [CAN buses (ayrıntılı rehber, İngilizce)](../../CAN.md) · [Örnek: Ethernet üzerinden CAN hattı](../use-cases/can-over-ethernet.md)
