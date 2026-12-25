**🌐 [Türkçe](VIRTUAL-COM.md) · [English](../VIRTUAL-COM.md)**

# Sanal COM portları (istemci tarafı)

ser2netweb her seri portu bir TCP/UDP uç noktası olarak sunar. **Uzaktaki** bir seri portu
bir uygulamaya **yerel** bir port olarak göstermek için ser2netweb'i istemci tarafında bir
yönlendiriciyle (redirector) birlikte kullanırsınız. En ucuzundan başlayarak üç düzey vardır.

## 1. pySerial / RFC2217 konuşan uygulamalar (sürücü gerekmez)

İstemci uygulamanız pySerial kullanıyorsa (Python araçlarının çoğu, birçok SCADA/test betiği),
onu doğrudan eşlemeye yöneltin — sanal COM gerekmez. Baud/parite/RTS/DTR değişikliklerinin
karşıya geçmesi için eşlemenin **protokolünü `rfc2217`** yapın:

```python
import serial
ser = serial.serial_for_url("rfc2217://HOST:4001", baudrate=19200, timeout=1)
ser.write(b"hello")            # uzaktaki seri cihaza gider
print(ser.read(16))
ser.baudrate = 115200          # RFC2217 ile uzaktaki portta uygulanır
```

Bu yol `tests/serial/test_rfc2217.py` ile test edilir (sunucuya karşı gerçek bir `rfc2217://`
istemcisi, çalışırken baud değişikliği dahil); yani birlikte çalışabilirlik CI'da doğrulanır.

Sunucunun bir RFC 2217 istemcisinin ayarlarıyla yaptıkları:

- Uzaktaki portun alamadığı bir ayar (seri sürücünün reddettiği bir değer ya da bozuk veya
  ayrılmış bir değer), RFC 2217'nin dediği gibi mevcut ayarla yanıtlanır ve port onu korur;
  pySerial o zaman `ValueError: remote rejected value` fırlatır ve bağlantı açık
  kalır.
- Seri cihaz kaybolursa (bir USB adaptörü çıkarılırsa), ser2netweb portu yeniden açarken
  istemci bağlı kalır; bu arada değiştirdiği ayarlar yanıtlanır ve port geri gelince geçerli
  olur. Yeniden açılan porta istemcinin baud hızı, veri bitleri, paritesi, stop bitleri, akış
  denetimi ve RTS/DTR'si verilir; böylece oturum eskisi gibi sürer (yeniden açılan port
  bunlardan birini reddederse istemcinin bağlantısı kesilir ve log hangisi olduğunu söyler).
  Dışarı bağlanan (`client` modu) bir RFC 2217 eşlemesi yalnızca seri portu açıkken
  bağlanır.
- Varsayılan olarak bir istemcinin yaptığı ayarlar, o ayrıldıktan sonra da port yeniden
  açılana kadar portta kalır. **RFC 2217 istemcisi ayrılınca seri port ayarlarını geri yükle**'yi
  (`options.rfc2217_restore_on_disconnect`) işaretlerseniz istemcinin bağlantısı kesildiğinde
  (gönderdiği veri porttan çıkınca; sonraki istemci bunu en çok 2 sn bekler)
  port eşlemenin baud hızına, veri bitlerine, paritesine, stop bitlerine ve akış denetimine geri
  döner; böylece sonraki istemci, web konsolu, MQTT ve bir trace eşlemenin söylediğini görür.
  RTS/DTR olduğu gibi bırakılır, çünkü onları değiştirmek birçok kartı sıfırlar (ESP32/Arduino otomatik reset).
- Komutlar veriyle sıralarını korur: bir istemcinin bir ayar değişikliğinden önce yazdığı, eski
  ayarla gider (değişiklik o veri porttan çıkana kadar, en çok 2 sn bekler) ve bir purge'den
  önce yazılan veri de purge'den önce porta verilir.
- BREAK: pySerial'in `send_break()` ve `break_condition`'ı (SET-CONTROL BREAK açık/kapalı) ile
  bir telnet IAC BRK, seri hatta onlardan önce yazılan veriden sonra ulaşır. Salt okunur bir
  eşlemede ulaşmazlar; yine de SET-CONTROL istendiği gibi onaylanır (pySerial'in `open()`'ı
  başka her yanıtta başarısız olur; sorgular gerçek durumu bildirir). Bir istemcinin açık
  bıraktığı BREAK, bağlantısı kesilince kapatılır.
- Sorgular ve diğer istekler yanıtlanır: SIGNATURE (`ser2net` ya da eşlemenin **RFC 2217
  imzası**), BREAK / DTR / RTS durumu, gelen yöndeki akış denetimi ve hat/modem durum
  maskeleri. Akış denetimi aynı anda tek moddur (XON/XOFF RTS/CTS'i kapatır, tersi de
  geçerli). DSR/DTR'li bir eşleme DSR/DTR akış denetimi bildirir; "akış denetimi yok" isteği
  onu açık bırakır, çünkü pySerial bunu her `open()`'da ister. pySerial'in sunucusunun
  ayarlayamadıkları (yalnızca gelen yönde, DCD, DTR ya da DSR akış denetimi) mevcut ayarla
  reddedilir. FLOWCONTROL-SUSPEND/RESUME alınır ama istemcinin verisini bekletmez.

## 2. Linux — eski uygulamalar için gerçek bir `/dev/tty*`

**Bir `rfc2217` eşlemesi: ttynvt** (özgür ve açık kaynak, bir CUSE karakter aygıtı;
dağıtımın paketlemediği yerde kaynağından derleyin), ayarları yerel bir seri portta olduğu gibi uzaktaki porta ulaşan bir tty
oluşturur: uygulamanın baud hızı, paritesi, RTS ve DTR'si cihaza gider.

```bash
sudo ttynvt -n ttyNVT0 -S HOST:4001     # HOST:4001'deki rfc2217 eşlemesi -> /dev/ttyNVT0
# şimdi eski uygulamayı /dev/ttyNVT0'a yöneltin (kullanıcınıza ona bir seri porta verir gibi erişim verin)
```

**Bir `raw` eşlemesi: `socat`**, uygulamanızın normal bir seri port gibi açtığı bir sözde
terminal (PTY) oluşturur. Yalnızca veriyi taşır: uygulamanın ayarladığı baud hızı ya da parite
PTY'de kalır; bu yüzden seri ayarları sunucudaki eşlemede sabitleyin. Onu `/dev`'e bağlamak
root ister ve root'un oluşturduğu PTY, socat'a aksi söylenmedikçe root'a aittir; bu yüzden
ona kullanıcınızı ve grubunuzu verin:

```bash
# HOST:4001'deki raw eşleme  ->  yerel /dev/ttyV0, sizin kullanabileceğiniz
sudo socat -d -d PTY,link=/dev/ttyV0,raw,echo=0,user="$USER",group=dialout,mode=660 TCP:HOST:4001
# şimdi eski uygulamayı /dev/ttyV0'a yöneltin
```

socat'ı bir `rfc2217` ya da `telnet` eşlemesiyle kullanmayın: onların anlaşma baytları — bir
rfc2217 eşlemesi bunları bir istemci bağlanır bağlanmaz gönderir — uygulamaya veri olarak
ulaşır. (pySerial'in `python3 -m serial.rfc2217`'si bir öz-test, yönlendirici değil; onun
`tcp_serial_redirect` örneği de yerel bir seri portu TCP üzerinden sunar — ters yön.)

## 3. Windows — eski uygulamalar için gerçek bir `COMx`

Yalnızca `COM3` açabilen Windows uygulamaları istemcide bir sanal COM sürücüsüne ihtiyaç duyar.

**Ücretsiz (açık kaynak):** [com0com](https://sourceforge.net/projects/com0com/) + hub4com'un
(aynı projeden) `com2tcp-rfc2217.bat` betiği, bir **`rfc2217`** eşlemesine
karşı:

```bat
REM bağlı bir sanal çift oluşturun, ör. COM10 <-> CNCB0  (com0com kurulum arayüzü)
REM sonra CNCB0'ı ser2netweb rfc2217 eşlemesine köprüleyin (hub4com'un klasöründe):
com2tcp-rfc2217.bat \\.\CNCB0 HOST 4001
REM eski uygulama COM10'u açar; baud hızı, paritesi, RTS ve DTR'si cihaza ulaşır
```

`com2tcp --telnet` (com0com'un eski aracı) RFC 2217 değil, düz telnet konuşur: veri geçer, ama
uygulamanın COM10'da yaptığı ayarlar uzaktaki porta hiç ulaşmaz. Onu yalnızca seri ayarları
sunucuda sabitlenmiş bir `raw` ya da `telnet` eşlemesine karşı kullanın.

> Not: com0com'un son sürümü 2018'dendir; Secure Boot açık Windows 10/11'de imzalı sürümü
> gerekebilir ya da test sertifikasına izin vermek gerekebilir. `hub4com` bir sanal
> portu birkaç tüketiciye dağıtabilir.

**Ticari (anahtar teslim, imzalı sürücüler)** — bunlardan herhangi birini ser2netweb'in
**`rfc2217`** eşlemesinin portuna yöneltin; COMx'i onlar oluşturur ve yönlendirmeyi yapar:

- HW group **HW VSP3** (ücretsiz tek portlu sürüm)
- Tactical Software **Serial/IP**
- Electronic Team **Serial to Ethernet Connector**

## Eşleştirilmiş iki makine (hiç istemci sürücüsü olmadan)

ser2netweb çalıştıran iki host arasında bir seri bağlantıyı tünellemek için (Moxa'nın "Pair
Connection"ı gibi): bir eşlemeyi **TCP sunucu** olarak çalıştırın ve diğer host'ta, aynı seri
ayarlarla sunucunun `IP:port`'una yönelen, **TCP istemci** modunda bir eşleme kurun. Artık
her iki tarafın yerel seri portu diğerininkini yansıtır.

## Hangi protokol?

- **raw** — en düşük ek yük; seri ayarlar eşlemenindir, sunucuda sabittir
  (socat PTY, `com2tcp --telnet`, TCP soketi açan uygulamalar).
- **rfc2217** — istemci baud/parite/RTS/DTR'yi uzaktan ayarlar; flash araçları ve test
  cihazları bunu ister; pySerial'in `rfc2217://`'si, ttynvt, `com2tcp-rfc2217.bat` ve ticari
  sürücüler bunu kullanır. socat için değil, o `raw` ister.
- **telnet** — IAC kaçışlı, 8 bit temiz akış; port denetimi yok.
