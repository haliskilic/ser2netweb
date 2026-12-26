---
title: "Konsol komutları, diziler, XMODEM/YMODEM"
description: "Sunucuda bir ya da birçok eşlemede çalışan kayıtlı konsol komutları ve adım adım diziler: beklemeler, denetimler, dökümler ve XMODEM / YMODEM ile gönderme."
---

**🌐 [Türkçe](console.md) · [English](../../user-guide/console.md)**

# Konsol komutları ve diziler

Bir eşlemenin konsolunun (**Konsol**) yanındaki **Komutlar** paneli, tarayıcıda değil
**sunucuda** çalışan komutları ve dizileri tutar: sayfayı kapatmak bir diziyi durdurmaz, REST
API de aynılarını çalıştırır. Operator ve admin'ler bu paneli cihaza yazan bir konsolda
(salt okunur olmayan, Modbus gateway olmayan bir ağ eşlemesi) görür; viewer'lar cihaza
yazamadığı için komutları yoktur.

![Bir konsolun Komutlar paneli: gönderilmiş kayıtlı bir komut ve çalıştırılmış "Set network address" dizisi, adımları işlerde](../../screenshots/tr/13-console-commands.png)

**Üç liste** `config.json`'da tutulur (`console_library`; hemen yazılır, canlı bir ayar
değildir: yeniden başlatma, *Varsayılana dön* ya da yeniden yükleme bir komutu geri almaz):

| Liste | Kim görür | Kim düzenler |
|---|---|---|
| **Ortak** | her operator ve admin | admin'ler |
| **Bu eşleme** | her operator ve admin | operator ve admin'ler |
| **Benim** | yalnızca o hesap, her tarayıcıdan (ve kişisel erişim token'ları) | o hesap |

Bir hesabı silmek onun listesini, bir eşlemeyi silmek (varsayılan olarak kaydedilince) onun
listesini siler; panodaki **Kopyala** (satırın **Diğer** menüsü) bir eşlemenin listesini
kopyasına da kopyalar (ortak ve kişisel listeler olduğu gibi kalır) — kitaplık bununla
5 MB'ı aşacaksa eşleme komutları olmadan kopyalanır ve bir uyarı bunu söyler.

**Komut** bir tıkla metin (satır sonuyla: CR, LF, CR LF ya da hiçbiri), hex baytlar ya da bir
tuş gönderir — Ctrl-A … Ctrl-Z, Esc, Enter, Tab, Backspace, Delete, Space ya da **BREAK**
(seri BREAK; 3.13.0'dan beri kendi süresiyle). *Şu sıklıkla tekrarla* ile her N saniyede (0,1 ile 86400 arası), başlarken
seçilen süre boyunca gönderilir — söylenmezse 1 saat, en fazla 24 saat, isteğe bağlı olarak en
fazla belli bir sayıda; iş ne zaman biteceğini gösterir — ya da düğmesine yeniden tıklanınca,
iş durdurulunca, eşleme durunca ya da kullanıcısının o eşlemedeki son konsolu kapandıktan
birkaç saniye sonra durur. Komut her istemci gibi yazar: portu tutmaz.

**Dizi** seçenekleri olan bir adım listesidir:
- **gönder**: metin (her satırından sonra satır sonu), hex baytlar ya da bir tuş;
- **bekle**: bir metin ya da düzenli ifade, zaman aşımı içinde (varsayılanı *Bekleme zaman
  aşımı*); bekleme, cihazın son gönderimden ya da son eşleşmeden sonra gönderdiğine bakar;
- **doğrula**: bir metin ya da düzenli ifade, zaman aşımı içinde cihazın son gönderimden beri
  gönderdiklerinde bulunmalı (bir beklemenin eşleştirdiği de olabilir). Çıktının en az son
  128 KB'ına bakılır (düzenli ifadede son 64 KB'ına): ardından bundan fazlası gelen bir metin
  için bekleme kullanın;
- **bekle (süre)**: N saniye;
- **DTR / RTS** (3.13.0): eşlemenin [hat eylemlerinden](#dtr-rts-ve-sıfırlama-desenleri) biri ya da
  kendi adımları;
- **Cihaz bunları gönderirse dur**: geldiğinde çalışmakta olan adımı başarısız kılan metinler
  ya da düzenli ifadeler (başında `re:`; `Unknown command`, `## Error`);
- **hız ayarı**: her karakterden ve her satırdan sonra bir bekleme; tam hızda karakter
  kaçıran cihazlar için;
- **yankı denetimi**: bir satırın sonu gitmeden önce cihaz satırı gönderildiği gibi
  yankılamış olmalı; yanlış yankı backspace'lerle silinir ve satır bir kez daha gönderilir,
  yine yanlışsa adım başarısız olur (komut hiç çalışmamıştır);
- **parametreler**: bir gönderme, bekleme ya da doğrulamadaki `{ipaddr}` dizi çalışırken
  sorulur (metin, tam sayı, IPv4 ya da MAC adresi, hex rakamlar ya da bir listeden biri;
  değerin uyması gereken isteğe bağlı bir desen; bir varsayılan). Bir değer kontrol
  karakteri içeremez (böylece ikinci bir satır ekleyemez) ve düzenli ifadede harfiyen
  eşleşir. Bir metin yine de kendi satırına bir komut ekleyebilir (`1; setenv bootcmd …`):
  bunun önemli olduğu ya da diziyi bir [yapay zekâ asistanının](ai-lab.md) çalıştırabileceği
  yerde bir liste, başka bir tür ya da değerin tamamının uyması gereken bir desen kullanın.
  *Önizleme* her adımı değerler yerleştirilmiş olarak, gönderileceği gibi gösterir.
  `{ipaddr}` metninin kendisi için `{{ipaddr}}` yazın; diğer her süslü parantez, komutlarda
  da, yazıldığı gibi gönderilir (`{"cmd":{"led":1}}`); `{{{ipaddr}}}` süslü parantez içinde
  değerdir. 3.12.0'a kadar her `{{` ve `}}` tek parantez olarak gönderilirdi: o zaman çift
  parantezle kaydedilmiş bir komut ya da dizi (`{{"led":1}}`, `\d{{2}}`) 3.12.1'den beri
  onları çift gönderir. Kayıt değiştirilmez; günlük her açılışta böyle öğelerin adlarını
  yazar: tek parantez gerekiyorsa tek yazın.

Düzenleyicide her adım ve her parametre için bir satır, bir de öğenin **JSON**'u vardır
(başka yere ya da REST API'ye kopyalamak için). Bir U-Boot örneği:

```json
{"kind": "sequence", "name": "IP adresini ayarla", "echo": true,
 "errors": [{"text": "Unknown command"}, {"regex": "## Error.*"}],
 "params": [{"name": "ipaddr", "kind": "ipv4"}],
 "steps": [{"type": "wait", "text": "Hit any key to stop autoboot", "timeout_s": 30},
           {"type": "send", "key": "space"},
           {"type": "wait", "text": "=> "},
           {"type": "send", "text": "setenv ipaddr {ipaddr}"},
           {"type": "wait", "text": "=> "},
           {"type": "send", "text": "printenv ipaddr"},
           {"type": "verify", "text": "ipaddr={ipaddr}"},
           {"type": "wait", "text": "=> "},
           {"type": "send", "text": "saveenv"},
           {"type": "verify", "text": "OK", "timeout_s": 10}]}
```

Bir öğe en fazla 1 MB (JSON'u), üç liste birlikte en fazla 5 MB olabilir; fazlası bir
mesajla reddedilir (413). Kitaplığı küçülten bir değişiklik her zaman kaydedilir (elle bir
düzenlemeden ya da geri yüklenen bir yedekten gelen 5 MB'tan büyük bir kitaplık
temizlenebilir). Bir çalıştırmanın değerleri doldurulunca bir adım en fazla 65536 karakter
olabilir ve değerler bir diziye en fazla 1 MB ekleyebilir.

**Düzenli ifadeler** (beklemeler, doğrulamalar, hata desenleri, parametre desenleri)
ser2netweb'in kendi sürecinde değil, ayrı bir işçi süreçte derlenir ve çalışır: birinin
derlenmesi 250 ms, her eşleştirme 100 ms işlemci zamanı alabilir ve bir dizinin ifadeleri
toplamda en fazla 64 KB olabilir. Bir öğe kaydedilirken ifadeleri deneme metinlerinde denenir
ve geçerli olmayan ya da çok yavaş olan (`(a+)+b`, `(\w+\s?)+=> $` …) bir mesajla reddedilir;
önizleme ya da çalıştırma geçerli olmayan bir ifadeyi ve deseni çok uzun süren bir parametre
değerini reddeder, cihazın çıktısında çok uzun süren bir bekleme, doğrulama ya da hata deseni
de adımını başarısız kılar (*bir düzenli ifade cihazın çıktısında çok yavaş kaldı ya da
geçerli değil*). İşçi süreç sona erer ya da başlatılamazsa adım *düzenli ifadeler
çalıştırılamadı* ile başarısız olur. Cihazın çıktısı büyüdükçe bir bekleme, son baktığı yerin
8 KB öncesinden yeniden bakar; süresi dolunca başladığı yerden beri gelen her şeye bir kez
daha bakar, böylece parça parça gelen 8 KB'tan uzun bir eşleşme o zaman, zaman aşımının
sonunda bulunur.

**Bir dizi çalışırken cihaza yalnızca o yazar** (dosya aktarımı da). Başlatma bölmesi şu an
başka kimlerin yazabileceğini listeler; bu sırada TCP ve UDP istemcilerinin, web
konsollarının ve sorgu dizesinin gönderdiği atılır, bir MQTT yazması (`<base topic>/tx`)
`…/tx/result`'ta `error: … holds the serial port` ile reddedilir, seri BREAK ve hat
ayarlarını (baud hızı, parite, akış kontrolü, DTR / RTS) değiştiren bir RFC 2217 isteği
uygulanmaz (salt okunur bir eşlemedeki gibi yanıtlanır), bir port havuzu yeni istemcilerini
diğer eşlemelere verir ve bu arada başlatılan bir komut ya da dizi reddedilir (REST: işin
kimliğiyle 409 `busy`). Bir istemcinin ayrılışının hatta geri koyduğu şeyler — bir RFC 2217
istemcisinin ayarları (*bağlantı kesilince geri yükle*), açık bıraktığı bir BREAK — ve
eşlemenin kendi kapanış metni (son istemci ayrıldı) ile açılış metni (port yeniden açıldı) iş
bitene ve son baytları porttan çıkana kadar bekler, sonra geldikleri sırayla gider (kapanış
metni yalnızca bu arada bir istemci geri gelmediyse); böylece iş hattı başladığı gibi tutar;
hemen ardından başlatılan bir iş de bunu bekler.
Cihazın gönderdiğini herkes almayı sürdürür. İşin sonucu atılanı ya da reddedileni kaynağına
göre sayar. (Sparkplug
yazmaları olan tek eşleme türü Modbus gateway'dir; orada dizi çalışmaz.)

**İşler:** panel eşlemenin işlerini durumuyla (sırada, çalışıyor, bitti, başarısız,
durduruldu, yarıda kaldı), çalışan adımı, her adımın sonucunu (biri nerede ve neden başarısız
oldu: zaman aşımı, hiçbir şey bulamayan bir doğrulama, yanlış yankı, bir hata metni, açık
olmayan port, duran eşleme) ve **Döküm**'ü gösterir: gönderilen ve alınanlar, zamanlarıyla,
bir metin dosyası olarak. Çalışan bir iş dökümünün son 1 MB'ını bellekte tutar; bitince
sonucu ve dökümü veri klasöründeki `jobs/` altına (gzip) yazılır ve yeniden başlatmalardan
sonra da tutulur: son 500 iş ya da 200 MB, hangisi önce dolarsa, en eskiler önce gider.
ser2netweb durduğunda (çökme, elektrik kesintisi) çalışmakta olan bir iş sonraki açılışta
*yarıda kaldı* olarak listelenir (dökümü kaybolur). Duran ya da yeniden başlayan bir eşleme
işlerini bitirir; tekrarlanan bir komut, onu başlatan artık yazamadığında da biter (hesap
silindi ya da viewer yapıldı, REST token'ı silindi ya da süresi doldu, başlatıldığı kişisel
erişim token'ı silindi, süresi doldu ya da tümüyle kapatıldı, açık erişim kapatıldı).
Dökümler ve parametrelerin değerleri olduğu gibi tutulur — bir dizinin yazdığı parola da dahil
hiçbir şey maskelenmez — trace'lerde ve trafik geçmişinde olduğu gibi: onları okuyabilen
(operator ve admin'ler) görür. İş listesi her işi her operatöre gösterir, birinin kişisel
listesindeki bir dizinin adımlarını da (hex görünümü onlara gönderileni zaten gösterir):
kişisel liste tanımı o hesaba saklar, bir çalıştırmanın gönderdiğini değil.

**Birden çok eşlemede:** *Birden çok eşleme…* kayıtlı bir diziyi seçilen eşlemelerde aynı anda
(aynı anda 32, en fazla 256) her birinin kendi değerleriyle çalıştırır: değerleri tabloya yaz
ya da tabloyu dolduran bir CSV yapıştır ya da yükle (`mapping` — eşlemenin kimliği ya da adı —
ve parametrelerle bir başlık satırı, her eşleme için bir satır; UTF-8: bir tablonun CSV'sini
*CSV UTF-8* olarak kaydet, yoksa adlardaki Türkçe harfler bozulur). Her satır önce denetlenir;
yanlış bir satır bütün çalıştırmayı reddeder. Sonuçta her eşleme için bir satır vardır:
bitti, ya da durduğu adım ve nedeni.

**Dosya gönder:** *Dosya gönder…* en fazla 64 MB'lık bir dosyayı **XMODEM** (128 baytlık
bloklar, alıcının istediği gibi sağlama toplamı ya da CRC-16), **XMODEM-1K** (1024 baytlık
bloklar, CRC-16) ya da **YMODEM** (önce dosyanın adı ve boyutu; bir toplu gönderimde birden
çok dosya) ile gönderir. Önce cihazda alıcıyı başlat (U-Boot: `loadx`, `loady`; sonra dosyayı
bekler): aktarım onu 60 sn bekler. Alıcının reddettiği ya da yanıtlamadığı bir blok yeniden
gönderilir (en çok 10 kez) — yalnızca bir NAK ya da yanıt gelmemesi yeniden gönderir, başka
her bayt (ilk bloğun üstünden geçen bir alıcı "C"'si, hat gürültüsü) atlanır, iki kez giden
bir blok onaylandığında öbür kopyasının yanıtı (üstünden geçen bir başlangıç NAK'ı, zaman
aşımının hemen ardından gelen bir onay) — bloğun hattaki süresi artı 0,25 sn — beklenip atılır,
böylece hiçbir yanıt sonraki bloğun yanıtı sanılmaz (bu, elindeki bir bloğa hemen yanıt veren
bir alıcı varsayar: U-Boot'un `loadx` / `loady`'si, `rx` / `rb` ve yaygın önyükleyiciler
öyledir); aktarım ancak alıcı her bloğu ve sonu onayladığında *bitti* olur; **Durdur** onu iptal eder (alıcıya
art arda CAN karakterleri), iptal eden bir alıcı da. İkili bir dosyanın baytlarını kaybettiren bir hat — XON/XOFF
akış kontrolü, 8'den az veri biti — dosya yüklenmeden önce reddedilir. İlerleme işte görünür;
yüklenen dosya gönderilince silinir (bu arada veri klasöründeki `transfers/` onu tutar; tek bir
dosya doğrudan oraya gider, bir YMODEM toplu gönderiminin dosyaları önce sistemin geçici
klasöründen geçer).

**Denetim kaydı:** her çalıştırma ve aktarım başlarken ve biterken kim, eşleme, komut ya da
dizi, değerler ve sonuçla kaydedilir (`console_run`, `console_run_end`, `console_repeat`,
`console_transfer`, `console_bulk`, `console_job_stop`, `console_library_add` / `_update` /
`_delete`; REST API'ninkiler başında `api_` ile); bir işin portu tuttuğunu eşlemenin logu
söyler. Özellik geliştirenler için: `ser2netweb/sequences/`, adım motorunu, işleri ve yazma
kilidini yeniden kullanılabilir bir API olarak belgeler.

## Önceki çıktı

3.13.0'dan beri konsol, cihazın en son gönderdikleriyle açılır: daha önce gelmiş bir çökme
iletisi ya da giriş istemi hemen ekrandadır. Bu bölüm iki gri satırın arasında durur: ilk ve
son baytının saatini gösteren *önceki çıktı* ile *buradan sonrası canlı*. Terminal, önceki
çıktının içindeki sorgulara (`ESC [ c`) yanıt vermez; o çıktının açık bıraktıkları (renkler,
alternatif ekran, gizli imleç) canlı veriden önce eski hâline döner.

Ne kadarının tutulacağını eşleme formunda *Trace ve konsol* altındaki *Konsoldaki
önceki çıktı (KB)* belirler (REST API'de `options.console_replay_kb`): değiştirilmedikçe
16 KB, en çok 256; `0` kapatır ve konsol eskisi gibi boş açılır. Sınırları:

- Eşleme başladığı andan itibaren, açık konsol yokken de bellekte tutulur: eşlemenin ya da
  ser2netweb'in yeniden başlaması ve eşlemede kaydedilen bir değişiklik onu sıfırlar. Daha
  eskisi için [trafik geçmişini](traffic-history.md) kullanın.
- Yalnızca cihazın gönderdiklerini tutar. Yazılanı geri yansıtan bir cihaz onu da gönderir;
  konsolu sonra açan kişi, viewer'lar da, son komutları görür. Bunu istemediğiniz yerde `0` yapın.
- Tutulandan fazlası geldiyse bir sonraki satırın başından, satır sonu olmayan bir çıktıda bir
  sonraki satır başı karakterinden (CR) ya da kaçış dizisinden başlar.
- Yalnızca web konsolunun metin görünümü gösterir: ağ istemcileri ve hex görünümü yalnızca
  canlı veriyi alır, Modbus gateway hiç tutmaz. Seri↔seri köprüde, o konsolun canlı
  gösterdiği gibi, iki portun da gönderdiklerini tutar.

## Hatta bir yapay zekâ asistanı varken

![Bir asistanın çalıştığı hattın konsolu: adı, neden çalıştığı ve son gönderdiği; Devral ve Asistanlara kapat düğmeleri](../../screenshots/tr/19-console-assistant.png)

3.14.0'dan beri konsol (ve CAN hattının sayfası), terminalin üstünde o hatta hangi yapay zekâ
asistanının ya da test düzeneğinin [asistan token'ıyla](ai-lab.md) çalıştığını, nedenini ve
operatörlere en son ne gönderdiğini söyler. Öncelik insanlarda:

- **Bir şey yazdığınızda ya da hatta başka bir işlem yaptığınızda** (komut, DTR / RTS, BREAK, yeniden
  başlatma, CAN hattına bir çerçeve) hat sizin olur: asistanın ayırması, çalışan işleri ve o an
  yaptığı işlem hemen biter, yanıt bekleyen istekleri geri çekilir ve son işleminizden bir dakika
  sonrasına kadar hiçbir asistan orada iş yapmaz. Yarıda kesilen bir DTR / RTS dizisi hatları son
  adımlarının bırakacağı durumda bırakır, BREAK kapatılır, porta çoktan verilmiş baytlar da
  sizinkilerden önce gider. Terminalin cihaza kendiliğinden verdiği yanıtlar yazmak sayılmaz.
- **Devral** hiçbir şey göndermeden aynısını yapar.
- **Sizin başlattığınız iş sonuna kadar sürer**: hatta bir konsol işi, bir CAN gönderimi, önyükleyici
  üzerinden bir yazma ya da benzeri bir iş çalışırken asistanın işlemi, en başta da yeniden
  başlatma, geri çevrilir. Asistana neyin çalıştığı ve kimin başlattığı söylenir. Onay vermek de
  bunu değiştirmez.
- **Asistanlara kapat** hattı hepsine kapatır: 1 saatliğine, 8 saatliğine ya da biri yeniden açana
  kadar. ser2netweb'in yeniden başlaması bunu değiştirmez: süre işlemeye devam eder.

Oturum açmadan girişe izin verilen yerde, web sayfalarını öyle açan biri de insan sayılır, asistanın
kendi bilgisayarından açan da: önce soran bir token varsa [girişi zorunlu tutun](security.md). REST
API token'ıyla yapılan bir çağrı sayılmaz: seri hatta o da bir istemcidir ve asistan yalnızca bir
istemcinin yazdığı son bayttan 5 saniye sonrasına kadar bekler.

**Asistanlar** sayfası (operatörler ve yöneticiler için; bağlantısı bir asistan token'ı olunca
görünür) hepsini bir arada gösterir: bir kişinin yanıtını bekleyen işlemler bütün baytlarıyla,
asistanların çalıştığı ve asistanlara kapalı hatlar, son 200 işlem, onlardan ayrı olarak geri
çevrilen son 100 işlem ve **Tüm asistanları duraklat**. Bu düğme hepsini anında durdurur ve
ser2netweb yeniden başlasa bile, biri yeniden izin verene kadar sürer. Her sayfanın üst
çubuğunda, bağlantının yanındaki sayı kaç işlemin beklediğini gösterir.

- *Bir kez izin ver* yalnızca o işlem içindir; *15 dakika izin ver* o token'ın o hattaki, istekte
  adı geçen türden her işlemini kapsar. İki türden bir işlem (önyükleme istemini de yanıtlayan bir
  sıfırlama) bunu söyleyen tek bir istektir.
- **Hayır** yanıtından sonra token o hatta bir dakika, üst üste üçüncüsünden sonra 10 dakika
  boyunca yeni istek gönderemez. Bunun ne zaman biteceği sayfada ve konsolda yazar; **Şimdi
  sorabilsin** ve *Asistanlara yeniden aç* bunu hemen bitirir. Birlikte bekleyen isteklere verilen
  hayırlar tek sayılır, üstünden bir saat geçen bir hayır artık sayılmaz. 2 dakika içinde yanıt
  gelmezse o da hayır sayılır.
- Bir istek, yeri bir saniye boyunca değişmeden kalınca yanıtlanabilir; o ana kadar düğmeleri
  soluk durur. Böylece çift tıklama ya da başka bir şey için yaptığınız tıklama sıradaki isteğe izin
  vermez. Yanıtlanan istek kısa bir süre yerinde kalır; kimin, ne zaman yanıtladığı ve sonucu
  üstünde yazar: örneğin yalnızca bir bölümünün gönderildiği ya da hattın yeniden başlatıldıktan
  sonra çalışmadığı. Biri sizden önce davrandıysa aynı bilgiyi, yanında
  **Devral** ile görürsünüz.
- Yanıt o an bağlı olan cihaz içindir: hattın portu, seri ayarları, ağda bağlandığı adres ya da CAN
  hattının adaptörü veya bit hızı değişince o hattaki ayırmalar, istekler ve izinler biter.

Denetim kaydı yanıtları `assistant_approve` ve `assistant_deny`, kimsenin yanıtlamadığı bir isteği
de `assistant_unanswered` olarak tutar.

## BREAK ve SysRq

Operatör konsolunun üstündeki **BREAK gönder**, seri hattı break durumunda tutar: eşlemenin
*BREAK süresi (ms)* ayarı başka bir şey demedikçe 0,25 sn (3.13.0; 50 ile 3000 arası, *Veri
işleme* altında; `options.break_ms`). Aynı süre bir telnet istemcisinin ve bir dizinin BREAK'i
için de geçerlidir; RFC 2217 istemcisi durumu kendisi açıp kapatır. Düğmenin yanındaki **▾**
menüsünde dahası var:

- **Uzun BREAK**: 1 saniye.
- **Her saniye tekrarla**: *Tekrarlamayı durdur* seçilene, eşlemedeki son konsolun kapandıktan
  birkaç saniye sonrasına ya da en çok 60 saniyeye kadar. Sunucuda çalışır ve **İşler** altında
  görünür. Açılışının yalnızca bir anında dinleyen cihazlar içindir, örneğin bir Cisco
  yönlendiricinin ROM monitörü (parola kurtarma): önce bunu başlatın, sonra cihazı açın.
- **Linux SysRq**: bir BREAK ve hemen ardından tek bir tuş; port o sırada başkasına kapalıdır,
  böylece yazılan başka bir şey tuş yerine geçmez. `s` diskleri yazar, `u` onları salt okunur
  yapar, `b` hemen yeniden başlatır: bu sırayla gönderilince takılmış bir sunucu en az zararla
  yeniden başlar. `u`, `b`, `c`, `e`, `i` ve `o` önce sorar.

SysRq'nun çalışması için sunucunun çekirdeği bu seri portu konsol olarak kullanmalı
(`console=ttyS0,115200`) ve tuşa izin vermelidir: `sysctl kernel.sysrq` izin verilen grupların
toplamıdır, `1` hepsine izin verir; birçok dağıtım yalnızca birkaçına izin verir
(`echo 1 > /proc/sys/kernel/sysrq` ya da `/etc/sysctl.d/` altında `kernel.sysrq = 1`). Yanıt,
`sysrq: HELP : …`, konsola gelir. Sınırları:

- Salt okunur bir eşlemede, Modbus gateway'de, seri↔seri köprüde ve bir iş portu tutarken
  gönderilmez.
- Bazı donanımlar BREAK gelince durur (Sun ve eski Cisco'lar); BREAK sürerken cihaz da bir şey
  gönderemez.
- Bazı USB adaptörleri BREAK gönderemez (konsol bunu söyler) ya da hep aynı sürede gönderir (bu
  fark edilmez).

Her biri denetim kaydında, süresiyle ya da SysRq tuşuyla `mapping_break` olarak, hattın
geçmişinde de süresiyle BREAK olarak yer alır. REST API de bunları gönderir
([REST API](rest-api.md)).

## DTR, RTS ve sıfırlama desenleri

3.13.0'dan beri operatör konsolunun üstündeki **DTR / RTS** menüsü, seri portun bu iki çıkış
hattının durumunu gösterir ve değiştirir; eşlemenin adlandırılmış **hat eylemlerini**, örneğin
bir kartın sıfırlanmasını da uygular. Bu hatlar değişince birçok kart sıfırlanır: *Konsolda
uygulamadan önce sor* kapatılmadıkça eylem önce sorar.

Eylemler eşleme formunda, *Veri işleme → DTR / RTS eylemleri* altındadır (en çok 16; REST
API'de `options.line_actions`). Her birinin bir adı ve virgülle ayrılmış adımları vardır:

- `dtr on`, `dtr off`, `rts on`, `rts off`, `break on`, `break off` ve `100 ms` gibi süreler;
- bir sürenin önünde yazanlar birlikte değişir (Linux ve macOS'ta DTR ile RTS tek seferde) ve o
  kadar öyle kalır: `dtr off, rts on, 100 ms, rts off`;
- en çok 32 adım ve 10 saniye; `break on` sonunda `break off` ister.

*on*, hattın etkin olmasıdır. TTL adaptörlerinin çoğunda bu, pinde **düşük** seviyedir: RTS bir
reset girişine bağlıysa `rts on` kartı sıfırlamada tutar. Formda başlangıç için örnekler var;
kendi kartınızın bağlantısıyla karşılaştırın:

| Örnek | Nerede |
|---|---|
| ESP32 reset, ESP32 bootloader | alışılmış iki transistörlü devresi olan kartlar (RTS EN'e, DTR IO0'a) |
| Arduino reset | DTR'deki bir kondansatörle sıfırlanan kartlar |
| STM32 BOOT0 | DTR'si NRST'ye, RTS'si BOOT0'a bağlı bir adaptör (bazılarında tam tersi bağlıdır: kendi kartınızın bağlantısına bakın) |

Bir dizi, eylemi adıyla ya da kendi adımlarıyla uygular (*DTR /
RTS* adımı); REST API de aynısını yapar ve cihazın ardından gönderdiklerini yanıtta verebilir
([REST API](rest-api.md)). Sınırları:

- Desen nasıl biterse bitsin (durdurma, hata), hatlar son adımların bıraktığı durumda kalır.
- Salt okunur bir eşlemede, Modbus gateway'de ve seri↔seri köprüde, bir iş portu tutarken,
  portun kendisinin sürdüğü bir hatta (RTS/CTS akış denetimi ya da RS-485 ile RTS, DSR/DTR ile
  DTR) ve hatları kendisi ayarlayan bir RFC 2217 istemcisi bağlıyken reddedilir. Sanal bir
  portta (pseudo-terminal) bu hatlar yoktur.
- Süreler birkaç milisaniye, yoğun bir makinede daha fazla sapabilir: yaklaşık 10 ms ve üstü
  için uygundur.
- Hatlar, bir şey onları değiştirene ya da port yeniden açılana dek öyle kalır. *Seri portu
  yalnızca bir istemci bağlıyken aç* seçiliyse bu uzun sürmez: port son istemciden sonra kapanır.
- Her değişiklik denetim kaydına (`mapping_lines`) ve [hattın geçmişine](line-history.md)
  eylemin adıyla `serial-setting` olarak yazılır.

---

**Sonraki:** [Değişiklik geçmişi](change-history.md) · **İlgili:** [Kullanım](usage.md) · [Önyükleyici ortamı](bootloader.md) · [REST API](rest-api.md) · [Örnek: konsol sunucusu](../use-cases/console-server.md)
