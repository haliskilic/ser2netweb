**🌐 [Türkçe](MIGRATING-FROM-SER2NET.md) · [English](../MIGRATING-FROM-SER2NET.md)**

# Klasik ser2net'ten geçiş

ser2netweb (2.9.x'e kadar adı ser2net'ti), klasik `ser2net` servisiyle (Corey Minyard'ın C
programı; Debian, Ubuntu, Fedora ve diğerlerinin `ser2net` paketi) aynı amaca sahip ayrı bir
programdır; ondan türetilmemiştir. Klasik yapılandırmayı —
`/etc/ser2net/ser2net.yaml` (ser2net 4.x) ya da `/etc/ser2net.conf` (3.x) — okur ve her
bağlantıyı bir eşlemeye çevirir. Bu sayfa, geçmeden önce ne yapmanız gerektiğini ve neyin
farklı çalıştığını anlatır.

## Adımlar

1. **ser2netweb'i kurun** (standalone binary, Docker ya da kaynak: rehberin
   [*Kurulum & Çalıştırma*](kilavuz/install.md) sayfası)
   ve web arayüzünü açın. Servisini henüz klasik portlarda başlatmayın.
2. **Klasik dosyayı önizlemeyle içe aktarın.** **Ayarlar → Eşlemeleri dışa / içe aktar**
   bölümünde dosyayı seçip **İçe aktarmayı önizle**'ye basın: her bağlantı, dönüşeceği eşleme
   olarak, dışarıda kalan ya da farklı çalışan her şey için bir notla gösterilir. **İçe
   aktarmayı uygula**'ya basana kadar (4. adımdan sonra) hiçbir şey değişmez ve mevcut
   yapılandırma her durumda `backups/` içinde tutulur. *Birleştir* aynı adlı eşlemeleri
   günceller ve diğerlerini ekler; *Değiştir* hepsinin yerini alır. Tarayıcı olmadan REST API
   aynı dosyayı alır (operator ya da admin token'ı; `dry_run=true` ne yapacağını yanıtlar):
   ```bash
   curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: text/plain" \
     --data-binary @/etc/ser2net/ser2net.yaml \
     "http://127.0.0.1:8080/api/v1/import?mode=merge&dry_run=true"
   ```
   Yanıt satırları ve uyarıları listeler; `dry_run` olmadan onları uygular (uyarılar
   `all.log`'a da `import warning:` satırları olarak gider).
3. **Neyin devre dışı geldiğini ve nedenini okuyun.** Burada klasik ser2net'tekinden daha açık
   olacak bir bağlantı *devre dışı* olarak içe aktarılır, nedeni önizlemede ⚠ ile işaretlenir:
   TLS sertifikası ya da anahtarı bu host'ta değil, istemci sertifikalarının (`ssl(clientauth)`)
   burada CA dosyası yok, `certauth` (gtlssh girişi) ya da `dtls`, aktarılamayan bir `remaddr`
   ya da bind adresi, 0x80 ya da daha büyük bir bayt içeren bir açılış ya da kapanış dizesi,
   yalnızca veri alan bir cihaz (`wronly`, `rawlp`, `no-con-to-acc`) ya da önceki bir
   bağlantının kullandığı bir cihazdaki ikinci bir bağlantı. Her birini düzeltin, sonra etkinleştirin.
4. **Klasik servisi durdurup devre dışı bırakın** — içe aktarmayı uygulamadan önce, çünkü
   uygulama etkin eşlemeleri hemen başlatır ve klasik servis aynı dinleme portlarını ve seri
   cihazları tutar.
   ```bash
   sudo systemctl disable --now ser2net
   ```
   Paketinin unit'i `ser2net.service`; ser2netweb'in unit'leri `ser2netweb.service`,
   `ser2netweb@.service` ve binary'ninki (`ser2netweb.service` olarak kurulur), kendi
   `ser2netweb` kullanıcılarıyla; böylece ikisi yan yana kurulu kalabilir ve `ser2netweb-install.sh`
   klasik servisin unit'ine hiç dokunmaz (2.9.x'e kadar ser2netweb'in unit'leri klasik servisin adını taşıyordu).
   Paketi kaldırmak (`sudo apt remove ser2net`, `sudo dnf remove ser2net`) portları kalıcı
   olarak boşaltır; `apt remove` `/etc/ser2net/ser2net.yaml`'ı korur, `purge` siler.
5. **1024 altındaki portlar.** Klasik servis çoğunlukla root olarak çalışırdı; ser2netweb'in
   systemd unit'leri yetkisiz `ser2netweb` kullanıcısıyla çalışır ve bu kullanıcı 1024'ün
   altındaki bir portta dinleyemez (önizleme böyle portları adıyla gösterir). Servise
   `CAP_NET_BIND_SERVICE` yetkisini verin (rehberin [*1024 altı portlar*](kilavuz/service.md#1024-altı-portlar) bölümü) ya da eşlemeyi
   1024 ya da üstündeki bir porta taşıyın.
6. **Seri cihazlar.** `ser2netweb` kullanıcısı cihazların grubunda olmalıdır (`dialout`, Arch'ta
   `uucp`); bir port açılmıyorsa [`LINUX-SERIAL.md`](LINUX-SERIAL.md)'ye bakın.
7. İçe aktarmayı uygulayın, düzelttiğiniz eşlemeleri etkinleştirin ve panoyu kontrol edin.

Aynı dosyayı daha sonra yeniden içe aktarmak (*Birleştir*) dosyadan yalnızca dosyanın
söylediğini alır: bir eşleme o zamandan beri burada ayarlananı korur ve hiçbir zaman daha açık
hale gelmez (devre dışı bir eşleme devre dışı kalır; bind adresi, izin verilen istemciler ve
salt okunur genişletilmez; TLS kapatılmaz; burada dışarı bağlanan bir eşlemeye ya da seri-seri
köprüye çevrilen eşleme öyle kalır). Burada etkin olan bir eşleme yalnızca dosyada
`enable: off` (3.x: `off`) varsa ya da içe aktarmadan sonra seri portu etkin olan başka bir
eşlemede de kullanılıyorsa devre dışı bırakılır. Dosya başka bir cihaz belirtiyorsa eşlemenin
eski cihaza ait USB kimliği silinir.

## Farklı çalışanlar

- **Seri cihaz açık kalır.** Klasik ser2net bir cihazı bir istemci bağlandığında açar ve
  istemci ayrılınca kapatır; buradaki bir eşleme onu başlarken açar ve açık tutar. Bu
  yüzden:
  - `openstr` her istemci için değil, port açıldığında bir kez (ve kaybolan bir cihaz yeniden
    açıldıktan sonra yine) gönderilir; `closestr` son istemci ayrıldığında (port açık kalır);
  - DTR ve RTS istemci başına değiştirilmez, açılışta bir kez ayarlanır: DTR'de sıfırlanan bir
    kart (bir Arduino) her bağlantıda değil, eşleme başladığında sıfırlanır;
  - `hangup-when-done` ve `nobreak` eşlemede tutulur ama etkileri yoktur (önizleme bunu
    söyler);
  - bir TCP sunucu eşlemesinde klasik davranışı geri almak için **Seri portu yalnızca bir
    istemci bağlıyken aç**'ı (`network.open_on_connect`) işaretleyin: port o zaman ilk istemci
    için açılır ve sonuncusu ayrıldıktan biraz sonra kapanır, açılış dizesi bu açılışların her
    birinde gönderilir ve arada başka bir program cihazı kullanabilir. İçe aktarma bunu
    açmaz;
  - oturumlar arasında başka programlar cihazı kullanamaz: önce eşlemeyi durdurun.
- **Cihaz başına tek eşleme.** Birkaç klasik bağlantı tek bir cihazı paylaşabilir (her biri onu
  yalnızca kullanılırken açar); burada ilki onu tutar, sonrakiler devre dışı gelir. İki kez
  geçen bir dinleme portu bir kez içe aktarılır.
- **Kilitleme aktarılır:** 4.x `flock` (varsayılan olarak açık), **Portu kilitle (flock)** ile
  **Port açıkken diğer programları dışarıda tut** (`TIOCEXCL`) olur; `uucplock` da **Başka bir
  programın UUCP kilit dosyasıyla kilitlediği portu açma** olur; ser2netweb
  kendi kilit dosyalarını oluşturmaz.
- **TLS:** sertifikası ve anahtarı bu host'ta olan `ssl` TLS'i korur; istemci sertifikaları
  (`clientauth`) belirttiği CA dosyasına (`CA=`) göre denetlenir. UDP'de burada TLS yoktur.
- **İstemciler:** `remaddr` izin verilen istemci IP'leri olur (portlar değil, yalnızca adresler
  ve alt ağlar); `kickolduser` ve `max-connections` aktarılır; bir RFC 2217 eşlemesi tek
  istemci alır.
- **UDP** yalnızca raw'dır, SCTP de TCP olur. Bir ağ ya da IPMI connector'ı (yerel bir seri
  port değil) ve bir unix-socket accepter'ı atlanır.
- **Banner'lar ve dizeler:** `\d`, `\p`, `\N`, `\I`, `\r`, `\n` ve diğer kaçış dizileri
  çevrilir; karşılığı olmayan biri önizlemede adıyla gösterilir. 0x80 ya da daha büyük bir bayt
  burada UTF-8 olarak (iki bayt) gönderilir.
- **Trace'ler:** eşleme başına, iki yönü de içeren tek bir trace dosyası; veri klasörünün
  `traces/` dizininde tutulur ve boyuta göre döndürülür (`trace-read` tek başına içe aktarılmaz:
  buradaki bir trace istemcilerin gönderdiklerini de kaydeder).
- **UDP sabit uzak adresleri** eşlemenin UDP hedefleri olur (**Cihazın çıktısını ayrıca şuraya
  gönder**), her biri bir notla: bir UDP bağlantısında 4.x `remaddr: !addr,port` ve
  `connback: udp,addr,port`, 3.x'te de portlu `remaddr=addr,port` (klasik ser2net
  cihazın bütün trafiğini böyle bir adrese gönderir). Yalnızca portlu bir IP adresi hedef
  olabilir, eşlemenin dinlediği adres ailesinden olmak üzere; `255.255.255.255` ayrıca
  **Broadcast'e izin ver**'i işaretler. Bir `remaddr` adresi yine kimin gönderebileceğini
  sınırlar; bir `connback` adresi sınırlamaz. Bir TCP bağlantısında geri bağlanma adresi eskisi gibi içe aktarılmaz.
- **chardelay**, dosya onu bir raw bağlantıda ayarlıyorsa **paketleme** olur: `chardelay:
  true`, `chardelay-scale` / `chardelay-min` / `chardelay-max`'ten biri ya da `sendon` (4.x);
  3.x'te `chardelay` anahtar sözcüğü ya da `chardelay-…=` seçeneklerinden biri. Paketleme
  boşluğu, klasik ser2net'in bir bayttan sonraki kendi beklemesidir: (karakter başına bit ×
  100000 × chardelay-scale) ÷ baud hızı mikrosaniye, en az `chardelay-min` ve hiçbir zaman
  `chardelay-max`'ten fazla değil, tam milisaniye olarak (varsayılanlarla 9600 8N1: 2083 µs →
  3 ms); çerçeve boyutu onun tamponudur (`dev-to-net-bufsize`, 64 bayt), çünkü burada
  `chardelay-max` gibi bir zaman sınırı yoktur ve kesintisiz bir akışta beklemeyi sınırlayan
  çerçeve boyutudur; `sendon` paketleme ayırıcısıdır (en çok 16 bayt). chardelay hakkında
  hiçbir şey söylemeyen bir dosya, klasik varsayılan açık olsa da paketleme almaz: veri burada
  geldiği gibi iletilir; ağ üzerinde 2 karakterlik bir bekleme de buna denk düşer. `chardelay:
  false` da öyledir; telnet ve RFC 2217 bağlantıları paketlenmez (chardelay seçenekleri
  içe aktarılmayanlar arasında listelenir).
- **Rotator'lar**, klasiğinin yaptığı gibi sırayla dağıtan **port havuzları** (Ayarlar → Port
  havuzları) olur (boş bir bağlantı araması, son istemciyi alan bağlantının ardından başlar);
  üyeleri rotator'ın TCP bağlantılarıdır. Bir havuz eşlemelerini
  eşlemelerin sırasıyla dener (rotator onları başka bir sırayla listeliyorsa bir not bunu
  söyler), bir istemciyi yalnızca çalışan bir eşlemeye verir (klasik rotator kapatılmış
  bağlantıları da kullanırdı) ve ona o eşlemenin protokolünü verir. Nedeniyle birlikte içe
  aktarılmayanlar: UDP'deki, `ssl` / `certauth` ile ya da bir host adında dinleyen bir rotator,
  portunu bir bağlantının kullandığı bir rotator, `authdir` / `pamauth` / `allowed-users`
  seçenekleri ve üye olarak UDP bağlantıları ile TLS'li bağlantılar. Adı burada zaten olan bir
  havuz olduğu gibi bırakılır; içe aktarılan eşlemeler ona katılır.
- **Bir notla dışarıda kalanlar:** LED'ler, mDNS, `telnet-brk-on-sync`, bilinmeyen seçenekler.

## Seçenek seçenek

| Klasik (4.x / 3.x) | Burada |
|---|---|
| `accepter: tcp,[host,]port` / `port:raw:` | o adreste ve portta TCP sunucu, protokol `raw` |
| `telnet,tcp,…` / `port:telnet:` | protokol `telnet` |
| `telnet(rfc2217),tcp,…` / `remctl` | protokol `rfc2217` |
| `udp,…` | UDP (raw) |
| `ipv4,` / `ipv6,` / `ipv6n4,` | adres ailesi; `ipv6n4` IPv4 ve IPv6 alır (*Tüm arayüzler (IPv4 + IPv6)*) |
| `ssl(key=,cert=,CA=,clientauth)` | o dosyalarla TLS; istemci sertifikaları o CA'dan |
| `certauth`, `dtls` | devre dışı içe aktarılır |
| `connector: serialdev,<device>,9600n81,…` | seri port ve çerçeve ayarları (sözcüklerle de: `EVEN 8DATABITS 1STOPBIT`) |
| `rtscts`, `xonxoff` | akış denetimi (yalnızca biri; ikisi de varsa RTS/CTS) |
| `dtr=`, `rts=` (`-dtr`, `-rts`) | açılışta RTS / DTR |
| `rs485=` | içe aktarılmaz (bir not): RS-485'i eşlemenin seri ayarlarında ayarlayın |
| `flock`, `uucplock` | port kilitleme (yukarıda) |
| `hangup-when-done`, `nobreak` | tutulur, etkisi yok |
| `rdonly` | **Salt okunur** |
| `local=false` | içe aktarılmaz (modem hatları izlenmez) |
| `wronly`, `rawlp` | devre dışı içe aktarılır |
| `kickolduser`, `max-connections` | **Eski istemciyi at**, **En fazla bağlantı** |
| `timeout` | **Boşta zaman aşımı (sn)** |
| `remaddr` | **İzin verilen istemci IP'leri / CIDR'lar** |
| UDP: `remaddr: !addr,port`, `connback` (4.x), `remaddr=addr,port` (3.x) | **Cihazın çıktısını ayrıca şuraya gönder** (UDP hedefleri) |
| `chardelay: true`, `chardelay-scale` / `-min` / `-max`, `dev-to-net-bufsize`, `sendon` (raw) | **Paketleme boşluğu**, **Paketleme çerçeve boyutu**, **Paketleme ayırıcısı** |
| `rotator:` / `ROTATOR:` | `rotate` ile bir port havuzu; TCP bağlantıları onu adıyla belirtir (**Port havuzu**) |
| `no-acc-to-con` | **Salt okunur** |
| `no-con-to-acc` | devre dışı içe aktarılır |
| `banner`, `openstr`, `closestr`, `closeon` | eşlemenin dizeleri (kaçış dizileri çevrilir) |
| `signature` (RFC 2217) | **RFC 2217 imzası** |
| `trace-both` / `trace-read` / `trace-write`, `trace-*-hexdump`, `-timestamp` | **Trace dosyası adı**, **Trace'i hex döküm olarak yaz** |
| LED'ler, mDNS, `chardelay: false`, telnet / RFC 2217'de chardelay | içe aktarılmaz |
| `enable: off` / `port:off:` | devre dışı içe aktarılır |
| `default:` (ve sınıflar), `define`, `*(name)` | klasik ser2net'in uyguladığı gibi her bağlantıya uygulanır |

İçe aktarılan her bağlantı diğer eşlemeler gibi düzenlenebilir, başlatılabilir ve dışa
aktarılabilir; klasik dosyanın kendisi hiçbir zaman değiştirilmez.
