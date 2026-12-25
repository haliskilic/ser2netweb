---
title: "Önyükleyici ortamı: U-Boot (Önizleme)"
description: "Bir kartın U-Boot ortamını seri konsolu üzerinden okuyun, karşılaştırın ve yazın; tarayıcıdan ya da REST API'den: anlık görüntüler, profiller (Önizleme)."
---

**🌐 [Türkçe](bootloader.md) · [English](../../user-guide/bootloader.md)**

# Önyükleyici ortamı

Bir kartın U-Boot ortamını seri konsolu üzerinden okumak, karşılaştırmak ve yazmak; tarayıcıdan ya da REST API'den (Önizleme).

> **Önizleme (3.6.0).** Çalışır ve sınanmıştır, yine de değişebilir. **Sınananlar:**
> Debian'ın U-Boot 2019.07, 2021.01, 2023.01, 2024.01 ve 2025.01 sürümleri QEMU'da (CI'da:
> okuma, üç yazma yöntemi, saveenv'in başarısı ve başarısızlığı, durdurmalar, bozuk bir
> kayıtlı kopya) ve bir U-Boot benzetimi (hush ve basit ayrıştırıcı, ortam ve sürüm başına
> saveenv yanıtları, Linux ve `fw_setenv`, özel profiller, meşgul kartlar, yer değiştirmiş
> adaptörler). **Henüz sınanmayanlar:** gerçek kartlar ve üretici U-Boot'ları (başka
> ortamlar, başka istemler ve yanıtlar). **Otomatik sıfırlama kapalıdır:** bir yönetici
> ayarlayana kadar (eşleme → **Diğer** → **Düzenle** → **Önyükleyici**) eşlemenin sıfırlaması *yok*tur.
> Gördüklerinizi bildirin — işin dökümü
> (kartın önyükleyici bölmesinde *İşler*; gizli değerler `******` görünür), kart ve U-Boot
> sürümü —
> bir [issue](https://github.com/haliskilic/ser2netweb/issues) olarak. `GET /api/v1/info`'da
> `bootloader-env` özelliği `preview` altında da listelenir.

![Bir eşleme konsolunun önyükleyici bölmesi (Önizleme): kartın anlık görüntüleri, ikisi karşılaştırılmış](../../screenshots/tr/12-bootloader.png)

Bir kartın **U-Boot ortamı** (özel bir profille başka bir önyükleyicinin ya da bir cihaz
CLI'ının ayarları da) seri konsolu üzerinden okunur, karşılaştırılır ve yazılır; tarayıcıdan
ya da REST API'den. [Konsol dizilerinin](console.md) üzerine kuruludur: her
işlem, çalışırken portu tek başına tutan, denetim kaydına geçen ve dökümü saklanan bir iştir.

**Nerede:** önyükleyicisini bir yöneticinin ayarladığı bir eşlemenin (3.8.0: eşleme →
**Diğer** → **Düzenle** → **Önyükleyici**, aşağıda; *yok* olarak ayarlanmış bir eşleme hiçbir yerde
bundan bir şey göstermez) eşleme tablosunda, operatörler ve yöneticiler için adının altında
bir satırı vardır — türü (**U-Boot** ya da **diğer**) ve durumu: *varsayılanla aynı* ya da
*varsayılandan farklı* (en yeni anlık görüntüsünün varsayılan ortamıyla karşılaştırması,
*Varsayılanla karşılaştır*'ın söylediği gibi), *henüz okunmadı* (anlık görüntü yok),
*varsayılan yok*, *sorun* (varsayılan ortamı kullanılamıyor: profili yok, okunamıyor ya da
diğer önyükleyici türü için) ve bir iş kartın RAM'deki
ortamını değiştirip kaydetmeden bıraktığı sürece *kalıcı değil* — ve satırının **Diğer**
menüsünde, konsolunu önyükleyici bölmesiyle açan bir **Önyükleyici** öğesi. İzleyiciler
bunların hiçbirini görmez.
Konsoldaki **Önyükleyici…** düğmesi aynı bölmeyi açar: **Karttan oku**, **Varsayılanla
karşılaştır**, **Varsayılan ortama dön**, **Profil uygula…**, **Tek değişken…**, **Birkaç
kart…**, **Anlık görüntüler** ve **İşler**. Cihaza yazamayan bir konsolda — salt okunur bir
eşleme, bir Modbus gateway, bir seri↔seri köprü — iş çalışmaz ve bölme kayıtlı olanı
gösterir: **Varsayılanla karşılaştır**, **Anlık görüntüler** ve **İşler**.

- **Anlık görüntüler** bu karttan okunanları — okumaları, bir yazmanın sakladığı yedekleri
  ve yazmadan sonraki ortamı — en yenisi önde listeler: birini **görüntüle** ya da birini bu
  kartın başka bir anlık görüntüsüyle, **başka bir kartın** son ya da seçilen anlık
  görüntüsüyle (kartı, sonra *son anlık görüntüsü*nü ya da kendi görüntülerinden birini
  seç) veya eşlemenin **varsayılan ortamıyla** (varsa; *Varsayılanla karşılaştır*'ın son
  görüntü için yaptığı gibi: birleştir modunda yalnızca varsayılanın değişkenleri,
  korunan değişkenler hiçbir zaman) **karşılaştır**. Yöneticiler birini **profil olarak
  kaydeder** ya da siler.
- **İşler** bu kartın işlerini (ya da *Göster: tüm kartlar* ile her kartın işlerini;
  saklandıkları sürece silinmiş bir eşlemeninkileri de) listeler: durumları, **Ayrıntılar**
  (çalıştığındaki gibi sonucu), **Döküm** ve çalışan bir iş için **Durdur**.

**Ayarlar → Önyükleyici profilleri** (operatörler okur, yöneticiler düzenler; izleyiciler
görmez) **profilleri** — görüntüle, ekle, düzenle, sil ve her birinde onu birçok eşlemeye
birden uygulamak için **Birkaç kart…** — ve hâlâ bekleyen güç açma istekleriyle güç açma
deposunun alarmını gösteren **sıfırlama kuyruğunu** tutar. 3.7'ye kadar bunlar, anlık
görüntüler ve işlerle birlikte üst çubuktaki bir **Önyükleyici** sayfasındaydı; adresi,
`/bootenv`, artık Ayarlar → Önyükleyici profilleri'ne götürür.

![Ayarlar → Önyükleyici profilleri: profiller ve sıfırlama kuyruğu](../../screenshots/tr/12-bootloader-profiles.png)

**Bir eşlemenin önyükleyicisi** (3.8.0; eşleme → **Diğer** → **Düzenle** → **Önyükleyici**, yalnızca
yöneticiler — operatörler formun bu bölümünü görmez; ayarları gizli alanlar olmadan REST
API'den okuyabilirler). **Önyükleyici**: *yok* (varsayılan:
eşlemede hiçbir iş çalışmaz ve onun için önyükleyiciden hiçbir şey gösterilmez),
**U-Boot** ya da **diğer** (başka bir önyükleyici ya da bir cihazın kendi komutlarıyla
sürülen komut satırı). U-Boot ve diğer için şunları gösterir:

- **Varsayılan ortam:** kartın türünde bir profil (ya da *yok*; okunamayan bir profil
  sorunuyla listelenir, seçilemez), ona dönüşün kullandığı mod (birleştir ya da tam), yöntem
  A için RAM adresi, profilin parametrelerinin bu karttaki değerleri (boş olan saklanmaz: bir
  iş parametrenin o andaki profilde yazan varsayılanını alır; varsayılanı olmayan bir
  parametreye bir değer gerekir) ve kartın bildirmesi gereken kimlik (beklenen `serial#` ve
  `ethaddr`). Başka bir önyükleyici türü, diğer türün profilindeki bir varsayılan ortamı form
  kaydedilince kaldırır (DELETE); yeni türde bir profil seçilirse kalmaz.
- **Bağlantı:** önyükleyicinin komut istemi (boşsa karttan öğrenilir), bir komutun yanıtının
  ne kadar sürebileceği, otomatik açılış metni (bir düzenli ifade; yerleşik olanı U-Boot'un
  bilinen metinlerini tanır) ve otomatik açılışın nasıl durdurulacağı — bir tuş (Space,
  Enter, Ctrl-C) ya da `AUTOBOOT_KEYED`'in **durdurma metni** (gizli bir alan).
- **Sıfırlama:** *yok — hiçbir iş kartı sıfırlamaz* (varsayılan), kendi sıfırlama komutu,
  bir DTR ya da RTS darbesi (süresi ve kutupluluğu) ya da tek istek ya da iki istek (gücü
  kapat, bekle, gücü aç) olarak bir **webhook** — açılıp kapatılabilen bir priz —;
  webhook'ların URL'leri ve ek bir başlık satırı gizli alanlardır; sıfırlamadan sonraki
  bekleme.
- **Hız ve satır sınırları** (kapalı): karakter ve satır başına beklemeler, yansıma (echo)
  denetimi, `setenv` satırları için konsolun satır sınırı (256) ve sözcük sınırı (16).
- **Linux oturumu** (kapalı; yöntem C): kullanıcı, parola (gizli bir alan), kabuk istemi,
  `sudo`, `fw_printenv` / `fw_setenv` komutları ve geçici dosyalar için bir klasör.
- **Diğer önyükleyicinin komutları** (yalnızca *diğer* türünde): bir değişkenin nasıl
  atanacağı, silineceği, kalıcı kaydedileceği ve listeleneceği, listeden tek bir değişkeni
  okuyan düzenli ifade, fabrika ayarları, değerlerin tırnaklanması ve cihazın hata metinleri.

![Bir eşlemenin formu: Önyükleyici bölümü (U-Boot, bir varsayılan ortam, iki adımlı bir webhook sıfırlaması)](../../screenshots/tr/12-bootloader-form.png)

**Gizli alanlar** asla gösterilmez: form birinin **belirlendi**ğini söyler, boş bırakılan alan
onu korur, **Kayıtlı değeri sil** onu siler. Bu ayarlar eşleme uygulandığında — **Uygula**
ya da **Uygula ve varsayılan olarak kaydet**, yeni bir eşlemede **Eşleme oluştur** ya da
**Oluştur ve varsayılan olarak kaydet** — **hemen kaydedilir** ve
**eşlemenin canlı ve varsayılan ayarlarının parçası değildir**
([Canlı ve varsayılan ayarlar](live-settings.md)): *Varsayılana dön* ve yeniden
başlatma onları korur. Her değişiklikleri [değişiklik geçmişinde](change-history.md) bir
sürümdür ve eşlemenin altında gösterilir (3.9.0'dan beri); bir adminin eşlemeyi *O hâline
geri yükle*'mesi onları da geri getirir. Yalnızca Önyükleyici bölümü değiştiyse yalnızca o kaydedilir: eşleme
yeniden uygulanmaz, böylece istemcileri ve karttaki bir iş sürer; bir ret alanında gösterilir,
form açık kalır. Bir eşlemenin **Kopyala**'sı onları (gizli alanlar dahil; sunucuda
kalırlar) — sıfırlama webhook'unun URL'leri ve başlık satırı hariç: bir yönetici ona kendi
prizini verene kadar kopyanın webhook sıfırlaması *yok*tur, böylece asıl kartın gücünü asla
açıp kapatmaz — ve varsayılan ortamının profilini, modunu ve RAM adresini alır; öteki kartın
olan değerlerini ve kimliğini almaz. **Ayarlar → Eşlemeleri dışa / içe aktar** (3.9.0) da
onları eşlemeyle birlikte taşır — gizli alanları asla — varsayılan ortamıyla ve adını verdiği
profille birlikte; onları yalnızca bir yöneticinin içe aktarması alır ([Yapılandırma & durum
dosyaları](configuration.md) içinde *Önyükleyiciler eşlemeleriyle birlikte
taşınır*). Eşleme kaydedildiği hâlde önyükleyici ayarları
reddedilirse bir bildirim bunu söyler ve form, yazılanlarla ve nedeni kendi alanında olarak
yeniden açılır; form, onlar kaydedilene kadar kaydedilmemiş sayılır. Bu ayarlar başka yerde
(başka bir yönetici, bir sekme, REST API) değiştirilmeden önce açılmış bir form reddedilir ve
bunu söyler; yeniden kaydetmek o değişikliğin yerine yazar. Bu sürümün okuyamadığı ayarlar
(elle yapılmış bir düzenleme, başka bir sürümün bir alanı) okunabilenlerle açılır: kaydetmek
onların yerine yazar. Bir eşlemeyi *yok* yapmak diğer
ayarlarını (ve varsayılan ortamını) yeniden açıldığı zaman için korur. İşler yalnızca salt
okunur olmayan ve Modbus gateway olmayan bir ağ eşlemesinde, o çalışırken çalışır; diğerlerinde
bölme yalnızca kayıtlı verileri gösterir. REST API çağrıları `GET` / `PUT
/api/v1/mappings/<id>/bootloader`'dır (bkz. [REST API](rest-api.md)).

**Profiller**, `{ipaddr}` ya da `{serial}` gibi parametreler içerebilen (türleri ve
denetimleri dizilerdeki gibi) adlandırılmış değişken listeleridir (`ad=değer`; `ad=`
değişkeni siler). `${loadaddr}` U-Boot'un kendi değişken başvurusudur ve olduğu gibi kalır;
`{{ad}}`, `{ad}` metninin kendisidir. Bir profil elle yazılır, bir metinden içe aktarılır
(`fw_printenv` çıktısı olduğu gibi; U-Boot'un `printenv`'i — son satırından,
"Environment size"dan tanınır — ve `env export -t` ters eğik çizgiyi `\\` olarak kaçışlar:
ikincisi export biçimini ister) ya da bir anlık görüntüden veya
bir metinden kaydedilir — o zaman değerleri tam olarak yazdıklarını anlatır (süslü
parantezleri `{{…}}` olarak yazılır); olduğu gibi uygulanan bir metnin ya da dosyanın
parametresi yoktur. Seçenekleri nasıl yazılacağını
söyler: yöntem, yöntem A için RAM adresi (varsayılan
`${loadaddr}`; yoksa `${kernel_addr_r}`, `${scriptaddr}`, `${pxefile_addr_r}`), korunan
değişkenler, saveenv ve
sıfırlamadan sonraki denetim. **Karta nasıl ulaşılacağı eşlemenindir** (3.8.0, eşleme →
**Diğer** → **Düzenle** → **Önyükleyici**, yukarıda; 3.7'ye kadar profilindi): komut
istemi (boşsa öğrenilir), karakter ve satır başına duraklamalar, yansıma (echo) denetimi,
`setenv` satırları için konsolun satır sınırı (256) ve sözcük sınırı (16), sıfırlama
(**yok — varsayılan: hiçbir iş kartı sıfırlamaz**; ya da bir yöneticinin ayarladığı kartın
sıfırlama komutu, kutupluluğu ve süresiyle bir **DTR ya da RTS darbesi**, ya da bir
**webhook** — açılıp kapatılabilen bir priz; *Önce kartı sıfırla*, `reset: true` ve
sıfırlamadan sonraki denetim bunlardan birini ister), otomatik açılış metni ve nasıl durdurulacağı
(bir tuş ya da `AUTOBOOT_KEYED`'in durdurma metni) ve Linux çalıştıran bir kart için oturum
açma ile `fw_printenv` / `fw_setenv` komutları. Her iş, hangi profili uygularsa uygulasın
bunları kullanır. 3.7'den kalan bir profil kendi ayarlarını `config.json`'da hâlâ taşır,
kullanılmaz (düzenleyicisi bunu söyler; eski sürüme dönüş için saklanırlar). **Gizli
alanlar** — otomatik açılışı durduran
metin, Linux parolası, webhook'ların URL'leri ve başlık satırı — diğer parolalar gibi
`config.json`'da (`bootenv.boards.<eşleme kimliği>.credentials`) saklanır, hiç gösterilmez (sayfalarda,
REST API'de ve değişiklik geçmişinde REDACTED; boş bırakılan alan kayıtlı olanı korur).
Webhook'un gövdesi gizli bir alan değildir ve operatörler onu görür: bir prizin API anahtarını
başlık satırına ya da URL'ye koyun. URL'de kullanıcı adı ve parola olmaz
(`http://kullanici:parola@…` kaydedilirken reddedilir): bunları başlık satırına
`Authorization: Basic …` biçiminde yazın. Webhook'un URL'sindeki (yalnızca yolunda ve sorgusunda:
asla şemasında ya da ana bilgisayarında) ve gövdesindeki parametreler **eşlemenin varsayılan
ortamının değerleridir** — bir yöneticinin; asla bir operatörün değil, o hangi prizin
açılıp kapanacağını seçerdi —; URL'de URL kodlu, bir JSON gövdede JSON metni olarak
(parametreleri metinlerinin içinde olmalı), başka bir gövdede URL kodlu yazılır. İşin
dökümü durdurma metnini ve parolayı `******` olarak gösterir; trafik geçmişi baytları
gönderildiği gibi kaydeder.

**Tek ya da iki adımlı webhook sıfırlamaları, PDU başına bir kuyruktan.** Bir webhook
sıfırlaması (`options.reset.method` `"webhook"`) ya **tek bir istektir** (`webhook_mode`
`"single"`, varsayılan: bir PDU'nun güç döngüsü çağrısı — *Sıfırlama webhook URL'si*,
`webhook_method`, `webhook_body`) ya da **iki istek** (`"two_step"`: bir güç kapatma isteği
— *Güç kapatma webhook URL'si*, `off_method`, `off_body` —, ardından `off_s` saniye güçsüz
(0–300, varsayılan 5), ardından bir güç açma isteği — *Güç açma webhook URL'si*,
`on_method`, `on_body`); iki adım da başlık satırını ve yukarıdaki parametre
kurallarını kullanır; URL'leri olmayan bir webhook sıfırlaması eşlemenin önyükleyici
ayarları kaydedilirken reddedilir. `off_s`, PDU'nun kendi eklediği her gecikmeden ("gecikmeli kapatma" ya da
sıralama ayarı) uzun olmalıdır, yoksa güç açma isteği önce gelebilir.

Her istek hedefinin (şema, ana bilgisayar ve port, yazıldığı gibi: adıyla ve adresiyle ya da
http ve https üzerinden aynı PDU iki hedeftir) **sıfırlama kuyruğundan** geçer: PDU başına
aynı anda bir istek ve önceki istekten (başlangıcından ve bitişinden) en az bir saniye
sonra, gelen önce; böylece aynı anda sıfırlanan on kart bir PDU'ya on isteği birlikte
göndermez; farklı PDU'lara giden istekler yan yana gider. Bir yönetici ikisini de
Ayarlar → Önyükleyici profilleri'nde ayarlar (*Sıfırlama kuyruğu*,
`PUT /api/v1/bootenv/settings`, `config.json`'ın `bootenv.reset_queue` alanında saklanır;
canlı bir ayar değildir; bir değişiklik bekleyen isteklere de ulaşır), bir isteğin ne kadar bekleyebileceğini de
(varsayılan 300 sn): daha uzun bekleyen istek sıfırlama adımını başarısız kılar ("…
sıfırlama kuyruğunda … bekledi ve gönderilmedi"). İşin ilerlemesi kuyruktaki yerini
gösterir. İki adımlı bir sıfırlama güç kapatma ve güç açma isteklerini ayrı ayrı kuyruğa
koyar — kartın beklemesi kuyruğun dışındadır, böylece arada başka kartların istekleri
gider. Sıfırlamaları aynı prizi açıp kapatan (çözülmüş URL'leri aynı: iki konsollu tek bir
kart) iki eşleme birbirine karışmaz: önyükleyici ayarları onu webhook ile sıfırlayan bir
eşlemedeki iş o prizi **tüm çalışması boyunca** tutar (serial# ile çok kartlı bir işte
öteki kartların seri numaralarını beklerken tutmaz); böylece öteki
eşlemedeki iş o bitene kadar bekler ("aynı prizi açıp kapatan bir eşlemedeki başka bir iş
çalışıyor") ve ilki yazarken ya da kaydederken gücü kesemez. (Sıfırlaması webhook olmayan
bir eşleme hiçbir şey tutmaz: iki konsolun eşlemesine de aynı webhook sıfırlamasını verin.)

**Bir kart asla güçsüz bırakılmaz.** Güç kapatma isteği gitmeden önce veri klasörüne bir
kayıt yazılır (`bootenv/power-on.json`, atomik olarak, olay döngüsünün dışında, yalnızca
ser2netweb'in hesabının okuyabildiği bir klasörde — Windows'ta da; aynı anda birçok sıfırlama
birbirinin kaydını kaybettirmez ve bir okuyucu asla bir disk yazımını beklemez).
Eşlemeyi, işin uyguladığı profili ve parametre değerlerini, ayrıca güç açma isteğini
çözüldüğü gibi **sabitlenmiş** olarak tutar — yöntem, URL, gövde ve başlık satırı
(`config.json`'daki gizli bilgilerle aynı güven) —; böylece gücü kapatılan priz açılır. Her
deneme onu eşlemenin önyükleyici ayarlarının şimdi çözüldüğü istekle karşılaştırır:
yalnızca başlık satırının değeri
farklıysa (yenilenmiş bir token) yenisi kendiliğinden kullanılır; başka her fark — başka bir
URL, gövde ya da yöntem, başka bir başlık adı ya da isteği başka yere yönlendirebilecek bir
başlık (`Host`, `Forwarded`, `X-Forwarded-*`), silinmiş, önyükleyicisi kaldırılmış ya da
artık iki adımda sıfırlanmayan bir eşleme — sabitlenmiş isteği tutar ve bunu bölmede ve
Ayarlar → Önyükleyici profilleri'nde söyler (PDU'nun adresi yalnızca
yöneticilere; karşılaştırma bir sayfa her açıldığında yeniden yapılır, böylece son denemeden
beri düzenlenmiş ayarlar hemen görülür); bir yönetici açıkça **önyükleyici ayarlarının
şimdiki isteğini kullanabilir**: pencere iki isteği gösterir — yöntem, PDU (şema, ana makine
ve port), URL'nin parmak izi (`#…`, aynı URL için aynı; ayarlarda olduğu gibi bir webhook
URL'sinin yolu ve sorgusu asla gösterilmez: anahtarlar oralarda da durur, Home Assistant'ın
`/api/webhook/<id>`'si gibi) ve gövde —, yönetici onaylar ve kayıt ya da ayarlar sayfa onları
gösterdiğinden beri değiştiyse sunucu reddeder (409, "yeniden bakın", kaydın şimdiki
hâliyle; böylece yeniden onaylamak başarılı olabilir) (`{"use_current": true, "token": …,
"expect": …}` ile — bir yöneticinin `GET`'inin verdiği gibi; istekler ve özet yalnızca bir
yeniden hedefleme önerilirken vardır — `POST /api/v1/mappings/<id>/bootenv/power-on`; iki
hedefle denetim kaydına geçer). Eski isteğin o sırada süren bir denemesi yeniden hedeflenen
kaydı asla silmez: yeni istek ardından gönderilir ve yöneticinin aldığı yanıt onun yanıtıdır.

Güç açma isteği, kartın kendi güç kapatma isteği *bittikten* sonra gider — aynı anda iki
isteğe izin verilse de —, ne olursa olsun: kapatma başarısız oldu (bir ret, 4xx, kartın büyük
olasılıkla kapatılmadığı anlamına gelir — bu söylenir —, ama açma yine de gider), iş
beklerken durduruldu ya da başarısız oldu (o zaman hemen, kuyruğun aralığından sonra) ya da
ser2netweb duruyor. Güç açma istekleri kuyrukta diğerlerinin **önüne** geçer ve orada
**asla zaman aşımına uğramaz**. Sıfırlamanın işi beklemesindeyken kayıt **onun işinindir**:
bölme ve Ayarlar → Önyükleyici profilleri "iki adımlı bir sıfırlama sürüyor" der ve bir
yönetici onu ne yeniden
gönderebilir ne iptal edebilir (işi durdurmak da onu gönderir). Başarısız olan bir deneme —
2xx dışında her yanıt, hiç yanıt olmaması ya da HTTP olmayan her şey (SSH'a ulaşan yanlış
yazılmış bir port, bir TLS hatası) — **arka planda yeniden denenir**: 5 sn sonra, sonra 10,
20 … 5 dakikada bire kadar, sonsuza dek, yanıtlanana ya da bir yönetici iptal edene kadar;
yeniden deneme döngüsü izlenir ve bir hatayla biterse yeniden başlatılır. Her başarısızlık
günlüğe yazılır, eşlemenin önyükleyici bölmesinde ve Ayarlar → Önyükleyici profilleri'nde
gösterilir ve
*Kartın gücü kapalı olabilir* (`board_power_off`: PDU başına bir tane, kartlarını adlarıyla
verir; varsayılan olarak açık, *Seri cihaz kayboldu* işaretli olan yerlere de gönderilir)
bildirimi olarak gönderilir; orada bir yönetici onu hemen **yeniden gönderebilir** ya da kartın
gücünü denetledikten sonra **iptal edebilir** (`POST` / `DELETE
/api/v1/mappings/<id>/bootenv/power-on`, iptal gösterilen `token`'ı ister; ikisi de
yöneticinin adı ve sonucuyla denetim kaydına geçer). O zamana kadar o eşlemedeki (ya da onun
prizindeki) bir sonraki iş onu önce gönderir ve yanıtlanana kadar başka bir şey yapmaz — bir
durdurma işin beklemesini bitirir, isteği değil — ve güç geri geldiyse iş kartın açılışını
bir sıfırlamadan sonraki gibi yakalar; işin reddi nedenini, kaydın kimin olduğunu (belki aynı
prizdeki başka bir eşlemenin) ve nasıl temizleneceğini söyler. Bir arka plan denemesi, çalışan
bir işin tuttuğu bir prizi en fazla bir dakika bekler (sonra başarısız bir denemedir, yeniden
denenir).
Silinmiş bir eşlemenin kaydı bir yönetici iptal edene kadar kalır (Ayarlar → Önyükleyici
profilleri'nde listelenir, yeniden denenir).

Bir **sunucu durdurmasında** güç açma istekleri önce gider: `off_s` beklemesindeki bir
sıfırlama onu hemen bitirir ve güç açma isteğini gönderir (güçsüz kalınan sürenin kısalması,
güçsüz bırakılan bir karttan iyidir), saklananlar gönderilir ve yeni bir güç kapatma gitmez
(bir kartı kapatmak üzere olan bir sıfırlama temiz biçimde başarısız olur: "ser2netweb
duruyor"). Durdurmanın geri kalanıyla yan yana sürerler — saveenv yanıtını bekleyen işler
önce onu alır (en fazla 30 sn; o zamana kadar yanıt vermeyen bir saveenv işiyle birlikte
kesilir ve kartı işaretli kalır), sonra işler, eşlemeler ve portlar durur — ve o zamana kadar
yanıtlanmayanlar en sonda son bir bekleme alır: PDU başına her biri için yaklaşık 3 sn ve
yöneticinin aralığı, artı 10 sn, en fazla 110 sn. Buna sığıyorlarsa yöneticinin aralığını,
sığmıyorlarsa daha kısasını (en az 0,5 sn) kullanırlar. İki bekleme de durdurmanın geri
kalanının 20 sn'sinin üstüne eklenir (ondan önce 5 sn HTTP durdurması), böylece hiçbiri onu
kısaltmaz; bu, birkaç düzine kart için yeterli süredir. Gelen systemd unit'leri
`TimeoutStopSec=180`, `docker-compose.yml` ise `stop_grace_period: 180s` (`docker run
--stop-timeout 180`) ayarlar ve iki beklemeyi de, trafik geçmişinin kendi 4 sn'siyle birlikte
11 sn payla (en fazla 169 sn) karşılar; snap, Alpine ve Gentoo tariflerinin OpenRC betikleri
(`retry="TERM/180/KILL/5"`) ve Homebrew servisi (`stop_timeout 180`) da öyle; Windows,
durdurma ilerlediğini bildirdikçe bekler. Durdurmayı daha erken öldüren bir servis yöneticisi
(systemd'nin varsayılan 90 sn'si, Docker'ın 10 sn'si, OpenRC'nin 5 sn'si, MacPorts başlangıç
öğesinin 20 sn'si, FreeBSD kapanışında tüm servislere birlikte tanınan 90 sn'lik
`rcshutdown_timeout` — `service ser2netweb stop` kendisi bekler) kalanları diskte bırakır.
Yanıtlanmayan her şey
diskte kalır ve bir sonraki başlangıçta, eşlemesinde herhangi bir iş çalışmadan önce
gönderilir.
**Ayrıştırılamayan** bir `power-on.json` bir **alarmdır**: kenara taşınır
(`power-on.json.bad-<zaman>`, asla üzerine yazılmaz), günlüğe yazılır ve bildirilir;
içinden hâlâ okunabilen kayıtlar bir yöneticinin incelemesi için geri yazılır (her biri kartı
denetledikten sonra gönderilir ya da iptal edilir — yeniden başlatmalarda kalırlar, işlenmiş
olan geri gelmez); bir yönetici kartların gücünü denetleyip onaylayana kadar (Ayarlar →
Önyükleyici profilleri, `DELETE /api/v1/bootenv/power-on/unreadable`; bozuk kopya saklanır,
başlık satırları boşaltılır) bir kartı webhook ile sıfırlayabilecek işler reddedilir — yeniden başlatmadan
sonra da. **Okunamayan** biri (izinleri, bir G/Ç hatası)
asla taşınmaz ve üzerine yazılmaz: alarm bunu söyler ve 30 sn'de bir yeniden okunur. Her
webhook isteği denetim kaydındadır (`bootenv_reset_request`: eşleme, adım, hedef, HTTP durumu
ve kimin adına). Komut ve DTR / RTS sıfırlamaları kuyruğu kullanmaz; webhook istekleri asla
bir HTTP vekil sunucusundan geçmez (başlık satırı ve URL gizlidir).

**Bir uygulama sırasıyla şunları yapar** (her adım işin ilerlemesinde görünür):
1. **Komut istemine ulaşma:** önce dinlenir — yazdırmayı sürdüren bir kart (açılış, flash
   yazımı) rahat bırakılır ve ona hiçbir şey gönderilmez — sonra **Ctrl-U** (birinin konsolda
   yazıp bıraktığı satır silinir, çalıştırılmaz) ve bir **boşluk satırı** (boş bir komut).
   Asla tek başına Enter gönderilmez: U-Boot onu "son komutu yinele" diye okur (`run`, `sf`,
   `nand`, `env`, `tftpboot` … yinelenir) — bir oturum açma isteminde hariç. Ctrl-C yalnızca
   hiçbir şeyin çalışamayacağı yerde gönderilir: bir hush devam isteminde (`> `, birinin
   bıraktığı açık bir tırnak; yarım satır silinir, çalıştırılmaz) ve işin kendi satırı yarıda
   kesildikten sonra (bir geri alma bir şey yazmadan önce). **Yanıt vermeyen bir kart
   sıfırlanmaz:** birinin komutunu çalıştırıyor olabilir (`sf erase`, `mmc write` yalnızca
   Ctrl-C'yi yoklar), bu yüzden iş durur ("kart yanıt vermiyor"); ancak sıfırlaması istenmişse
   (`reset: true`), eşlemenin önyükleyici ayarlarında bir sıfırlama varsa, kimse bağlı değilse ve 60 saniyedir —
   bitmiş bir oturumdan da, eşleme yeniden başlatılmadan önce de — karta kimse bir şey
   göndermemişse sıfırlar ve bunu sıfırlamadan önce söyler. İstemi yanıt veren
   ama yöntem A ya da B seçildiği hâlde Linux çalıştıran bir kart önyükleyici ayarlarının dediği gibi sıfırlanır
   (bir okuma yalnızca istenirse; bir uygulama, kartı başka biri kullanmıyorsa ya da son 60
   saniyede ona bir şey göndermemişse, `reset: false` değilse); sonra otomatik açılış metni
   yakalanır, durdurma tuşu ya da metni gönderilir ve açılış metni okunur: "bad CRC, using
   default environment", kayıtlı ortamın yüklenmediğini söyler — bir yönetici zorlamadıkça
   hiçbir iş onun üzerine kaydetmez (eşleme işaretlenir); bir anlık görüntüyü geri yükleyin.
2. **Yoklama:** `version`, `help` (env import, env default, loady, loadx, crc32, saveenv),
   ayrıştırıcı (hush ya da basit olanı), ortamın boyutu ve sınırı, `bdinfo` (DRAM, relocaddr,
   yığın).
3. **Yedek:** `printenv -a` (adı "." ile başlayan değişkenler de — `.flags`, `.callbacks`;
   -a yoksa bir uyarıyla düz `printenv`), kartın kimliğiyle (serial#, ethaddr, board, sürüm)
   bir **anlık görüntü** olarak saklanır; geri yüklemek, o anlık görüntünün tam modda
   uygulanmasıdır. Bu gizli değişkenler asla yazılmaz ya da silinmez (tam mod onları bırakır,
   fabrika sıfırlaması siler: yedekte vardırlar).
   U-Boot ortamını kaçışlı yazdırır (ters eğik çizgiyi `\\`, satır sonunu satırın sonunda
   bir ters eğik çizgi olarak) ve "Environment size" ile bitirir: ikisi de böyle okunur; o
   satırı olmayan (yarıda kesilmiş) bir printenv işi hiçbir şey yazılmadan durdurur. Bu satır
   listenin uzunluğunu da söyler: yolda karakter kaybolduysa liste bir kez daha okunur, yine
   eksikse iş orada durur. Yedeği bu bilgisayarın diskinde saklanamayan (disk dolu,
   yazılamıyor) bir uygulama da orada durur.
4. **Denetimler**, hiçbir şey yazılmadan önce: uygulamadan sonraki ortam boyutu, kartın
   kimliği (beklenen bir `serial#`), korunan ve bir kez yazılabilen değişkenler, RAM adresinin
   DRAM içinde ve U-Boot'un kendi belleğinin altında olması (yöntem A yalnızca DRAM biliniyorsa
   ya da yöneticinin verdiği sabit bir adresle), bir `setenv` satırının taşıyabileceği değerler
   (tek tırnak, basit ayrıştırıcıda art arda boşluklar, satır uzunluğu), geri yazılması gereken
   her korunan değer (fabrika sıfırlaması `ethaddr` ve `serial#` dahil hepsini siler),
   `baudrate` (değiştirmek konsolu kaybettirir: yalnızca zorlanarak) ve Linux'ta varsayılan
   ortamını gösteren bir `fw_printenv` ("bad CRC": zorlanmadıkça reddedilir). Başarısız bir
   denetim hiçbir şey yazmaz.
5. **Yazma**, kendiliğinden seçilen ya da sabitlenen yöntemle: **A** — metnin RAM adresine
   `loady` ile (YMODEM; yoksa `loadx` = XMODEM) gönderilmesi, `crc32`'nin bizimkiyle
   karşılaştırılması, gerçek boyutla `env import -t`; **B** — her değişken için bir `setenv`
   satırı, ayrıştırıcıya göre kaçışlanmış, hızı ayarlı ve yansıması her zaman denetlenmiş;
   **C** — kart Linux çalıştırıyor ve otomatik açılışı durdurulmuyor: betik konsoldan base64
   kodlu bir here-document ile gider (hiçbir değer baytı kabuğa ulaşmaz), `cksum`'u denetlenir,
   ardından `fw_setenv -s`; geçici dosya silinir ve işin açtığı oturum kapatılır. Kendiliğinden seçimde kartta
   `env import`, loady ve güvenli bir RAM adresi varsa A, yoksa B alınır; Linux'ta bulunan
   bir kart C alır.
6. **Hepsinin geri okunması** ve amaçlananla karşılaştırma — yalnızca profilinkiler değil,
   her değişken: bir fark burada, `saveenv`'den önce durdurur.
7. **`saveenv`**: hush'ta `saveenv && echo s2n-saved-<nonce>` olarak gönderilir ve
   yalnızca nonce geri gelince kaydedilmiş sayılır — saveenv'in kendi dönüş kodu (başarısız
   her kaydetme, hiçbir şey yazdırmayanlar da, başarısızlık döner). Yanıtı da U-Boot'un
   kaynaklarının her ortam ve sürüm için yazdırdığı gibi okunur (2018.03 ve sonrası OK ya da
   `Failed (n)` ile biter; eskileri ortamın kendi satırlarıyla — NOR flash'ın "Protected 1
   sectors"ı, yedekli bir SPI flash'ın "Valid environment: 2"si; "No MMC card found", "**
   Bad device" başarısızlıktır — nonce geri gelse de; bir NAND'ın "Skipping bad block"u
   değildir). Basit ayrıştırıcıda (`&&` yok) yalnızca yanıt karar verir; bilinen bir başarı
   ya da başarısızlık olmayan bir yanıt kayıtlı ortamın **bilinmediği** anlamına gelir (asla
   "kaydedildi" değil) — "Saving Environment to …"dan sonra hiçbir şey gelmemesi de (bir
   EEPROM, NVRAM ya da DataFlash başarısızlıkta da bir şey yazdırmaz). Bir başarısızlık,
   bütün ortamın yeniden okunmasının (yalnızca profilinkiler değil, her değişken amaçlandığı
   gibi mi) ardından bir kez daha denenir — saveenv'in yanıtı U-Boot'un varsayılan ortamına
   düştüğünü söylüyorsa değil (başarısız bir SPI flash yoklaması: o zaman asla kaydetmeyin,
   sıfırlayın), RAM'deki ortam değişmişse de değil. Kalıcı ortamı olmayan bir kart
   "uygulandı, kalıcı değil" gösterir. İstenirse **sıfırlayıp yeniden denetleme** (kayıtlı
   kopya bir sıfırlamadan sonra geri okunur; U-Boot o zaman "bad CRC" derse kayıtlı kopya
   bozuktur). saveenv çalışırken gelen bir durdurma onu kesmez: yanıtı beklenir; satırı
   daha yazılırken gelen bir durdurma satırı siler (Ctrl-U) ve geri alır — saveenv hiç
   çalışmadı, hiçbir şey beklenmez. Bir iş onu beklerken eşleme yeniden başlatılmaz, bir
   sunucu durdurması (işleri durdurmadan önce, en çok 30 saniye; kendi 20 saniyelik sınırı
   bu bekleme kadar uzar) bekler ve bir güncelleme çalışan her önyükleyici işini bekler
   (bağlantı noktasını kapatmak DTR ve RTS'yi düşürür; buna göre kablolanmış bir kartı
   sıfırlar).

**`saveenv`'den önce hiçbir şey kalıcı olmaz ve bir başarısızlık geri alınır:** bir iş
kartın RAM'deki ortamını ilk kez değiştirmeden önce o eşlemedeki kart diskte
**kaydedilmemiş değişiklikleri var** diye işaretlenir (konsolun bölmesinde görünür; işaret
kartın serial# ve ethaddr'ını tutar, böylece başka bir bağlantı noktasına geçmiş bir kart —
başka sırayla geri gelen USB adaptörleri — yine tanınır, işaretli eşlemedeki başka bir kart
da engellenmez); işaret, `saveenv` onları kaydettiğinde ya da iş onları geri aldığında
gider. Okunamayan bir işaret dosyası da işaret sayılır. Bir iş ilk değişikliğinden sonra
başarısız olursa ya da durdurulursa kart sıfırlanır (eşlemenin önyükleyici ayarlarında bir yolu varsa ve iş buna
izinliyse) ya da değişenler yedekten geri konur (bir değişken yalnızca yedek onun olmadığını
kanıtlıyorsa silinir) ve denetlenir. Bu yapılamazsa — ya da ser2netweb arada durur, çöker
ya da elektriği kesilirse — işaret kalır, yeniden başlatmadan sonra da: kart sıfırlanana
kadar orada hiçbir iş `saveenv` çalıştırmaz — o değişiklikleri de kaydederdi —; işaret,
kartı sıfırlayan bir işle (*Önce kartı sıfırla*, `"reset_first": true`), kart Linux
çalışırken bulunduğunda ya da bir yönetici kartı sıfırladıktan sonra kaldırdığında gider.
Bir işareti yalnızca **aynı kart** hakkındaki kanıt kaldırır: serial# ya da ethaddr'ı (ikisi
de olmayan bir kart için eşlemesi). Başka bir kartın sıfırlanması, geri alınması ya da
Linux'ta okunması — işaretli eşlemede ya da başka yerde — onu bırakır.

`saveenv` gönderilmiş ve başarı bildirilmemişse (bir flash hatası, bir zaman aşımı, bir
durdurma, hiçbir şey kanıtlamayan bir yanıt) kayıtlı ortam **bilinmez** ve doğru olduğu
bilinen tek kopya kartın RAM'indedir. İş, o karttaki sonraki her iş ve her ret bunu söyler:
**kartı sıfırlamayın ya da kapatmayın — bir okuma (pull) yapın ya da `saveenv`'i yineleyin**
(yeniden uygulayın: önce geri okuma denetlenir; ya da konsoldan `saveenv`). Kaydedilene
kadar hiçbir iş o kartı sıfırlamaz — ne önce sıfırlama, ne istenen bir sıfırlama, ne bir
geri almanınki — biri kaybı kabul etmedikçe: *Bir sıfırlama, saveenv'in saklayamadan
RAM'de bıraktığını kaybettirebilir*, `"ack_unsaved": true`. Kaydetmek (başarılı olan
herhangi bir işin saveenv'i) işareti kaldırır; bir yönetici de kaldırabilir. Tek ortam
kopyası olan bir kartta `saveenv` *sırasında* elektrik kesilirse U-Boot varsayılan
ortamıyla açılır ("bad CRC"): yedek anlık görüntüyü geri yükleyin; yedekli (redundant)
ortamlar güvenlidir.

Ortamı hiç kaydedilmemiş **yeni bir kart** "bad CRC, using default environment" ile açılır
— bozuk bir kopyayla aynı metin, bu yüzden iş orada durur. Yeni bir kart olduğunu bilen bir
yönetici *Yeni kart*ı işaretler (`"new_board": true`): iş o zaman profili U-Boot'un
varsayılan ortamının üzerine kaydeder (bir uyarı bunu söyler).

**Karta ne ulaşır:** değişken adları harf, rakam ve `_ . : / + @ % , # -` karakterlerinden
oluşur (`setenv`'in bayrak, `env import`'un yorum diye okuyacağı `-` ya da `#` ile başlamaz)
ve her komut satırında tırnak içinde yazılır; tek bir değişken bütün `printenv`'den okunur,
asla bir komutta adlandırılmaz; değerler hiçbir denetim karakteri (Ctrl-C, Esc, satır sonu)
içermez; ters eğik çizgi ya da tek tırnak içeren bir değeri yalnızca yöntem A (env import)
yazar — U-Boot'un ayrıştırıcıları ters eğik çizgiyi tek tırnak içinde de okur —; başka bir
önyükleyicinin tırnaklaması (komutları eşlemenin önyükleyici ayarlarında), o komutların
sürdüğü komut satırı içindir — `single` (tek tırnak ya
da ters eğik çizgi yok), `double` (`\ " $` ve ters tırnak kaçışlanır, `!` yok),
`backslash`, `none` (yalnızca düz değerler) — ve değerleri asla `-` ile başlamaz (şablonun
komutuna bir seçenek olurdu), bir `none` değerinin hiçbir sözcüğü de `-` ile başlamaz;
sıfırlama komutu parametresiz sabit bir komuttur; bir
sıfırlama webhook'unun yönlendirmesi izlenmez.

**Modlar:** **birleştir** (yalnızca listelenen değişkenler değişir), **tam** (diğerleri
silinir; korunanlar ve U-Boot'un çalışırken ayarladıkları — `ver`, `stdout`, `filesize`,
`baudrate` … — hariç), **fabrika** (`env default -a`, ardından üzerine profil). **Korunan
değişkenler** — `ethaddr`, `eth*addr`, `serial#` ve profilin kendi listesindekiler — fabrika
dahil her modda önce okunur ve sonra geri yazılır; kartta zaten olan birine profilin verdiği
değer yazılmaz (bir uyarı bunu söyler), bir yönetici işi **zorlamadıkça**; zorlama fabrika
sıfırlamasını da `env default -f -a` yapar. Değişkeni olmayan bir kart onu alır (yeni bir
kartın `{mac}` ile MAC adresi gibi).

**Bir eşlemenin varsayılan ortamı:** bir yönetici bir eşlemeye önyükleyicisinin türünde bir
profil, o kartın parametre değerlerini, ona hangi modla dönüleceğini (birleştir ya da tam),
RAM adresini ve beklenen `serial#` ile `ethaddr`'ı atar (eşleme → **Diğer** → **Düzenle** →
**Önyükleyici**). **Varsayılan ortama dön** onu uygular; operatörler bunu yöneticinin seçtiği
modla çalıştırabilir. *Varsayılanla karşılaştır*, kartın son anlık görüntüsünün ondan farkını
gösterir; eşleme tablosu da sonucu satırın durumu olarak gösterir.

**Birkaç kart:** tek bir profil (ya da her kartın varsayılan ortamı) birçok eşlemede birden;
kart başına değerler bir tablodan ya da satırları **eşlemeye** (kimlik ya da ad) veya kartın
**serial#**'ına göre anahtarlanan bir CSV'den — bu durumda her kart bildirdiği serial#'ın
satırını alır, satırı olmayan kart yazmadan önce durur; kartların hiçbiri yazmadan önce
hepsi serial#'larını okur (en çok 10 dakika; işi başlamadan biten bir kart beklenmez) ve
aynı serial#'ı bildiren iki kartın ikisi de durur (kopyalanmış ortamlar).

**Kim ne yapabilir:**

| | izleyici | operatör | yönetici |
|---|---|---|---|
| Profilleri (gizli alanlar olmadan) ve anlık görüntüleri görmek | – | evet | evet |
| Bir kartı okumak, karşılaştırmak | – | evet | evet |
| Kayıtlı bir profili birleştir modunda, tek değişkeni, varsayılan ortamı uygulamak | – | evet | evet |
| Tam ya da fabrika modu, zorlama, RAM adresi, kayıtlı profil olmayan bir ortam | – | – | evet |
| Profiller, varsayılan ortamlar, anlık görüntü silmek | – | – | evet |
| Bir eşlemenin önyükleyici ayarlarını okumak (gizli alanlar olmadan; REST API) | – | evet | evet |
| Bir eşlemenin önyükleyici ayarları (tür, sıfırlama, otomatik açılış, oturum, gizli alanlar) | – | – | evet |

**Önyükleyici: uygula** kapsamlı bir REST API token'ı (Ayarlar → REST API token'ı →
Diğer token'lar, bir yönetici oluşturur) yalnızca bu çağrılara ulaşır ve orada her modda bir
yöneticinin yaptığı
gibi uygular — hazırlık (provisioning) betikleri için; profilleri, varsayılanları ya da bir
eşlemenin önyükleyici ayarlarını düzenlemez. Bir operatörün `expect`'i yöneticinin varsayılan
ortama verdiği kimliğe eklenir, onun yerine geçmez. Her iş, kim çalıştırırsa çalıştırsın ve
hangi profili uygularsa uygulasın, eşlemenin kendi önyükleyici ayarlarını (sıfırlama,
webhook, oturum açma) kullanır.

**Saklanan:** profiller, varsayılan ortamlar ve (3.8.0) eşlemelerin önyükleyici ayarları
(`boards`) `config.json`'ın `bootenv` bölümünde (hemen
yazılır, canlı bir ayar değildir; 3.6.0'dan eski bir sürüm onu ilk kaydında düşürür), anlık
görüntüler veri klasörünün `bootenv/<eşleme>/` klasöründe (eşleme başına son 100), işler
konsolunkilerle birlikte (`jobs/`). Denetim kayıtları: her iş için `bootenv_job` /
`bootenv_job_end`, `bootenv_profile_add` / `_update` / `_delete`, `bootenv_default_set` /
`_clear`, `bootenv_board_set`, `bootenv_board_migrated`, `bootenv_snapshot_delete`,
`bootenv_bulk` (REST API'den `api_` ile).

**3.8.0'a yükseltmek:** 3.8.0'ın ilk açılışı (eski bir sürümün yazdığı bir `config.json`'da)
her eşlemeye önyükleyici ayarlarını bir kez verir ve kaydeder (her kayıtta olduğu gibi bir
yedekle): varsayılan ortamı olan bir eşleme o profilin bağlantı ayarlarını — sıfırlamasını,
otomatik açılışını, komut istemini, hızını, Linux oturumunu ve gizli alanlarını — ve türünü
alır; olmayan ama önyükleyicisi daha önce kullanılmış olan (veri klasöründe anlık
görüntüler, bir işaret, bir güç açma isteği ya da bir önyükleyici işi) bir eşleme, okumalarının
kullandığı gibi yerleşik ayarlarla U-Boot alır; diğer her eşleme *yok* alır ve önyükleyiciden
hiçbir şey göstermez. Açılış günlüğü ayar alan her eşlemeyi (ve hangi profilden aldığını)
yazar, denetim kaydında sayılarla tek bir `bootenv_board_migrated` kaydı vardır. Onları
eşleme → **Diğer** → **Düzenle** → **Önyükleyici**'den denetleyin: birkaç eşlemenin paylaştığı bir profil
her birine bir kopya verdi. Profiller eski bağlantı ayarlarını `config.json`'da kullanılmadan
tutar. **3.7.2'ye dönmek** çalışmaya devam eder, ama 3.8.0'da ayarlananları kaybeder: 3.7.2
eskisi gibi profillerin bağlantı ayarlarıyla çalışır (bir eşlemenin 3.8.0'da değiştirilen
önyükleyici ayarları orada yoktur) ve eşlemelerin ayarlarını ilk kaydında atar — 3.8.0'ın bir
sonraki açılışı onları profillerden yeniden oluşturur. 3.8.0'da kaldırılan bir varsayılan
ortam 3.7.2'de de yoktur.

**Denendiği yerler:** tuhaf durumlar için bir U-Boot benzetimi (env import yok, basit
ayrıştırıcı, crc32 yok, saveenv yok, bir kez yazılabilen değişkenler, anahtarlı otomatik
açılış, taşma, kaybolan karakterler) ve CI'da QEMU'nun 32 ve 64 bit Arm makineleri için
Debian'ın 2019.07, 2021.01, 2023.01, 2024.01 ve 2025.01 U-Boot derlemeleri
(`.github/workflows/bootenv-qemu.yml`).

---

**Sonraki:** [CAN hatları](can.md) · **İlgili:** [Konsol komutları ve diziler](console.md) · [REST API](rest-api.md) · [Örnek: konsol sunucusu](../use-cases/console-server.md)
