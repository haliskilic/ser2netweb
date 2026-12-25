---
title: "Arşiv hedefleri: SFTP, FTPS, SMB, WebDAV, S3"
description: "Her hattın trafik geçmişini dosya dosya bir klasöre, SFTP, FTPS, SMB, WebDAV ya da S3 uyumlu depolamaya gönderin; şifreli yapılandırma yedekleri de."
---

**🌐 [Türkçe](archives.md) · [English](../../user-guide/archives.md)**

# Arşiv hedefleri

*Ayarlar → Trafik geçmişi → Arşiv hedefleri…* (adminler) her hattın geçmişini başka
yerlerdeki klasörlere ve sunuculara dosya dosya gönderir; böylece geçmiş, hattın döngüsel
deposunun tuttuğundan daha uzun ve bu düğümün dışında da saklanır. Her hedef:

![Arşiv hedefleri: ilk yüklemesi yapılmış bir klasör ve zamanını bekleyen bir SFTP sunucusu](../../screenshots/tr/11-archive.png)

| Tür | Nereye | Notlar |
|---|---|---|
| Klasör | bu bilgisayarın bir klasörü: bir disk, bağlanmış bir SMB ya da NFS paylaşımı; Windows'ta bir UNC yolu da (`\\sunucu\paylaşım\klasör`) | ser2netweb'in çalıştığı hesap oraya yazabilmeli. Dosyalar `0640` olur, hiçbir zaman klasörün dışına yazılmaz: hiçbir klasör bir sembolik bağlantı (ya da bir Windows junction'ı) üzerinden oluşturulmaz, geçici bir adda bırakılmış bir bağlantı ya da ikinci bir sabit bağlantı reddedilir. Windows'ta yalnızca bir sürücü yolu (`D:\arsiv`) **Hizmet hesabıyla kimlik doğrula** olmadan kullanılabilir; bir UNC yolu (`\\?\UNC\…` da) için işaretlenmeli: Windows o sunucuda bu bilgisayarın kendi hesabıyla oturum açar; yalnızca kendi sunucularınızdan birini gösterin. Sürücüsü ya da sunucusu olmayan bir yol (`\arsiv`, `/arsiv`) hiçbir Python sürümünde tam yol sayılmaz |
| SFTP | SSH üzerinden bir sunucu; parola ya da özel anahtar (OpenSSH, parolalı da, ya da PEM) | **ana makine anahtarı sabitlenir**: *Bağlantıyı sına* sunucunun parmak izini gösterir, bir admin onu sunucunun kendisindekiyle (`ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub`) karşılaştırıp onaylar; ondan önce hiçbir şey gönderilmez, sonradan başka bir anahtar gösteren sunucu yeni anahtarı hedefin formunda, parola ve anahtarlar yeniden yazılarak onaylanana kadar reddedilir (ve bu söylenir; saklanan bir sır yalnızca onaylandığı sunucuya gider); orada yazılan başka bir sunucu adının ya da portun kendi anahtarı onaylanır. SSH ajanı, `~/.ssh/config` ve Kerberos kullanılmaz. SHA-1 RSA imzaları (`ssh-rsa`) kabul edilmez (asyncssh 2.25 ve sonrası): yalnızca bir RSA ana makine anahtarı olan ve onu yalnızca bu yolla imzalayan bir sunucuyla (7.2'den eski OpenSSH ya da 2020.79'dan eski Dropbear; örneğin eski bir NAS'ta) *ortak bir ana makine anahtarı türü yoktur* ve orada bir RSA özel anahtarı reddedilir — [Sorun giderme](troubleshooting.md#bir-sftp-arşiv-hedefi-sunucuyla-ortak-bir-ana-makine-anahtarı-türü-yok-diyor). Kendi iş parçacığında, olay döngüsünün dışında çalışır. `asyncssh` ve `bcrypt` gerekir (`pip install "ser2netweb[sftp]"`; çalıştırılabilir dosyalarda, imajda ve paket depolarındaki `.deb`/`.rpm` paketlerinde ikisi de vardır; Homebrew `bcrypt` olmadan `asyncssh` içerir, bu yüzden parolalar, şifresiz OpenSSH anahtarları ve PEM/PKCS#8 anahtarları orada çalışır; yalnızca bir SFTP hedefi kullanıldığında yüklenir) |
| FTPS | açık TLS'li FTP (`AUTH TLS`), veri kanalı da korunur; örtük FTPS (990 numaralı port) desteklenmez | sertifika sistemin CA'larına ya da bu bilgisayardaki bir CA dosyasına (özel bir CA) göre denetlenir |
| FTP | düz FTP | yalnızca **Bu ağa güveniyorum** ile: parola ve dosyalar ağdan açık olarak geçer |
| SMB | bir kullanıcı adı ve parolayla bir Windows ya da Samba paylaşımı (`paylaşım/klasör`; hiçbir zaman bu bilgisayarın kendi oturumu kullanılmaz) | *Bu ağa güveniyorum* işaretlenmedikçe SMB 3 şifrelemesi zorunludur. DFS yönlendirmeleri izlenmez: klasörü tutan sunucuyu ve paylaşımı yazın. `smbprotocol` gerekir (`pip install "ser2netweb[smb]"`; çalıştırılabilir dosyalar, imaj, `.deb`/`.rpm` ve Homebrew bunu içerir). Şimdiye kadar yalnızca benzetimli bir sunucuya karşı denendi: gerçek Windows ve Samba sunucularıyla ilgili bildirimler memnuniyetle karşılanır |
| WebDAV | bir `https://` klasörü (Nextcloud, ownCloud, bir NAS) | TLS üzerinden temel kimlik doğrulama; MKCOL, PUT, üzerine yazmayan MOVE |
| S3 uyumlu | AWS S3, MinIO, Ceph, Wasabi, Backblaze B2, Cloudflare R2 …: uç nokta, bölge, kova, anahtar öneki, erişim anahtarı ve gizli anahtar | istekler AWS Signature Version 4 ile imzalanır; path-style ya da virtual-hosted adresleme. Her PUT koşulludur (`If-None-Match: *`), böylece bir nesne hiçbir zaman değiştirilmez; yalnızca yazabilen bir anahtarla da (`s3:PutObject`; onun `HEAD` isteği 403 alır, bu "yok" sayılır) ve SHA-256'sını taşır (`x-amz-meta-sha256`): yanıtı kaybolduğu için yeniden gönderilen bir PUT kendi nesnesini tanır. Yalnızca yazabilen bir anahtarla bu anlaşılamaz, dosya başka bir adla yeniden gider (bir kopya, asla bir boşluk değil). Bu başlığı yok sayan bir depo (eski bir Ceph ya da MinIO) aynı adlı bir nesneyi değiştirir: böyle bir anahtara `s3:GetObject` de verin ki alınmış bir ad görülsün. Her dosya tek bir PUT ile gider (çok parçalı yükleme yok): deponun tek bir PUT için sınırı (AWS S3'te 5 GB) en büyük dosyadır |

Paketi eksik bir tür, onu kuran komutla birlikte kullanılamaz olarak listelenir.

**systemd servisiyle bir klasör:** hesabın hakları ne olursa olsun servis yalnızca kendi veri
klasörüne yazabilir (paketlerin, `ser2netweb-install.sh`'ın ve kaynak kod kopyasının
unit'lerinde `ProtectSystem=strict`). Arşivin klasörüne `sudo systemctl edit ser2netweb` ve
şu satırlarla izin verin, sonra `sudo systemctl restart ser2netweb`:

```ini
[Service]
ReadWritePaths=/mnt/archive
```

(`ReadWritePaths=-/mnt/archive` servisin klasör orada değilken de başlamasını sağlar.)

**Bağlı olmayan bir paylaşım:** bir klasör hedefine bir dosya gittikten sonra klasörünün orada
olması beklenir. Klasör yoksa (bu bilgisayar açıldığında NAS henüz hazır değildi) tur, bağlama
noktasının altında bu bilgisayarın diskine yazmak yerine başarısız olur ve bunu söyler; hatlar
yerini korur ve paylaşım geri gelince sürer. Bunun için bağlama noktasının kendisini değil,
paylaşımın içindeki bir klasörü yazın (`/mnt/nas/ser2netweb`). Aynı yerde yeni bir arşive
başlamak için klasörü elle yeniden oluşturun.

**Bir klasör hedefinin kullanabileceği klasörler** (3.6.1'den beri): varsayılan olarak
hesabın yazabildiği her klasör. Makineyi işleten kişi bunu bir klasör listesine (ve
içlerindekilere) daraltabilir; bu `config.json`'da ya da ortamda yapılır, web arayüzünden
ya da REST API'den hiçbir zaman yapılamaz; böylece web arayüzünün bir admini arşivi sistemin
kendi klasörlerine yöneltemez:

```json
"history": {"archive": {"allowed_folders": ["/mnt/archive", "/srv/s2n"], "destinations": []}}
```

ya da `SER2NETWEB_ARCHIVE_FOLDERS=/mnt/archive:/srv/s2n` (Windows'ta `;` ile ayrılır:
`D:\arsiv;\\nas\paylasim\s2n`); bu değişken ayarlı ve boş değilse `config.json`'ın
önüne geçer. Bir klasör listeyle ikisi de çözüldükten sonra karşılaştırılır: sembolik
bağlantılar ve Windows junction'ları izlenir, `..` çıkarılır; Windows'ta büyük/küçük harf,
`/` ya da `\` ve `\\?\` / `\\?\UNC\` önekleri fark etmez (bir paylaşım
`\\sunucu\paylaşım\…` olarak). Listenin dışındaki bir hedef kaydedilirken ya da
sınanırken nedeni ve listeyle reddedilir; listenin bir değişikliği (ya da artık başka yere
giden bir bağlantı) dışarıda bıraktığı kayıtlı bir hedefin sonraki turu aynı nedenle
başarısız olur ve dosyaları oraya hiç yazılmaz. Tam yol olmayan bir girdi log'da bir notla
atlanır; hiçbir girdisi kalmayan bir liste hiçbir klasöre izin vermez. Web arayüzü arşiv
hedeflerini kaydederken ve bir yapılandırma yedeği geri yüklenirken bu ayar olduğu gibi
kalır.

- **Dosyalar:** seri ve ağ hatları için bir biçim (metin, CSV, JSON Lines, pcapng, ham arşiv)
  ve CAN hatları için bir biçim (candump, ASC, TRC, BLF ya da aynıları), gzip (ham arşiv
  hariç), her hat ya da en az biri seçilen hatlar (*her hat* silinmiş bir hattın geçmişini de
  alır; sonradan silinen bir seçili hat, formda işareti kaldırılana kadar silindi diye
  işaretlenmiş olarak seçili kalır). Bir dosya
  `data/history/.archive-tmp` içinde hazırlanır ve yazılırken gzip ile sıkıştırılır; geçmişin
  saklandığı haliyle en fazla 256 MB'ını ve yazıldığı haliyle en fazla 256 MB tutar (orada
  kesilen bir dışa aktarım sonraki dosyada sürer). Veri diskini (diğer hedeflerin dosyalarıyla
  birlikte) ortak boş alan tabanının ve bir çalışma payının (32 MB, küçük bir diskte daha az)
  altına indiremez. Bu yer, geçmişin ortak tabanın üstünde tuttuğu tabanın içindedir ve geçmiş
  hazırlanan dosyaları boş sayar: geçmişler diski doldurduğunda da arşivleme sürer ve hiçbir
  zaman geçmişe yer açmak için kayıt sildirmez; yer yoksa tur başarısız olur ve ne kadar boş
  olduğunu söyler. Bir BLF dosyası
  en fazla 500 000 kayıt tutar (gönderilmeden önce bütün olarak hazırlanır; kalanı sonraki
  dosyaya gider). Dosyalar arşivin kendi iş parçacıklarında hazırlanır ve gönderilir; Geçmiş
  sekmesinin ya da seri portların kullandıklarında asla.
- **Ne zaman:** saatlik (varsayılan; tam saatten bir iki dakika sonra), günlük (yerel gece
  yarısından sonra) ya da bir hattın bir segmenti kapandığında. Böyle bir an ser2netweb
  çalışmıyorken geçtiyse (geceleri kapalı bir bilgisayar) tur bir sonraki başlangıçta yapılır.
  Zamanlama ne olursa olsun, **hedefin henüz almadığı kısım hattın boyutunun yarısına
  ulaştığında hat hemen yükler**; *Şimdi yükle* hemen gönderir. Yedekler işaretliyse
  `config.json`'daki bir değişiklik bir sonraki denetimde bir yedek gönderir.
- **Boşluk yok, çakışma yok:** bir hedef her hat için aldığı son kaydın numarasını ve hattın
  geçmişinin kimliğini tutar (`data/history/archive.json`) ve her yükleme hemen onun ardından
  başlar, yeniden başlatmadan sonra da. Bir dosyanın her denemesinden önce adı, kayıtları ve
  SHA-256'sı da oraya yazılır: kaybolan bir yanıttan ya da bir çökmeden sonraki tur dosyayı
  yerinde bulur (boyutu tam tutarsa) ve onu yeniden göndermek yerine tamamlar; boyutu
  söylemeyen bir sunucuya dosya yeniden gönderilir (bir boşluk yerine bir kopya). Bozulup
  yeniden yazılan bir `manifest.json` aynı geçmiştir (segmentleri aynıdır), hiçbir şey iki kez
  gönderilmez. Yeniden başlayan bir
  geçmiş — geçmişi silinip yeniden açılan bir hat, geri yüklenen bir yapılandırmanın geri
  getirdiği bir eşleme ya da CAN hattı kimliği, kaybolan bir geçmiş klasörü: kayıt
  numaraları yeniden başlar — ilk kaydından itibaren gönderilir ve sonraki dosya bunu söyler
  ("history began again"). Ham arşiv, segment kapandığında segment segment gönderilir
  (böylece `ser2netweb history verify` her zip'i tek başına doğrular): sessiz bir hattın ham
  arşivi, segmenti kapanana kadar hiçbir şey göndermez (hedef *segmentin kapanmasını
  bekliyor* gösterir). Bir hedefin biçimini
  değiştirmek aynı kayıttan devam eder (metinden sonra ham arşiv, değişikliğin düştüğü
  segmenti bütün olarak gönderir).
- **Her hat kendi başına:** neden ne olursa olsun başarısız olan bir hat (hedefin reddettiği
  bir klasör, dolu bir kota, paketi eksik bir biçim) diğerlerini durdurmaz: hedef *bazı hatlar
  başarısız* durumunu (REST API'de `state` `partial`) hat ve nedeniyle gösterir ve o hat için art arda üçüncü başarısızlıktan
  itibaren *archive_failing* gönderir (sürdüğü sürece en fazla günde bir kez). Hat ardından kendi bekleme süresini bekler (30 sn, 1, 2,
  5 … 30 dakika): bu sırada yeniden hazırlanmaz, süre dolunca zamanlama ne olursa olsun kendi
  turu onu yeniden dener (sayfa ne zaman olacağını söyler; *Şimdi yükle* hemen dener). BLF için `python-can` gerekir: o yoksa biçim
  hedef kaydedilirken reddedilir.
  Geçmişin geçebilecek bir nedenle okunamadığı bir dosya (dosya tanıtıcısı kalmamış, dosyayı
  başka bir program tutuyor, bir zaman aşımı) hiç gönderilmez: hat o turda başarısız olur,
  yerini korur ve bekleme süresinden sonra yeniden denenir; hiçbir şey atlanmaz. Dosyası
  beklerken ya da hazırlanırken hattın sildiği kayıtlar (boyutu ya da azalan disk için en eski
  segmenti) aşağıdaki gibi kaçırılmış olarak belirtilir, hiçbir zaman dosyada varmış gibi
  gösterilmez. Yalnızca baytları bozuk olan, emin olmak için yeniden okunan bir blok atlanır:
  ondan önceki kayıtlar gider, kayıtları sonraki dosyada (ve `.sha256`'sında) belirtilir,
  durumda sayılır (`damaged`) ve loglanır; arşiv ondan sonra devam eder. Dosyalar teker teker
  hazırlanır (bir dosyanın disk yeri beklerken değil, hazırlanırken ayrılır), böylece
  hazırlanmaları seri köprüleri hiçbir zaman bekletmez; gönderilmeleri paralel yürür.
- **Ulaşılamayan bir hedef** (ya da hiçbir hattın gitmediği bir hedef) zamanlaması ne olursa
  olsun 30 sn, 1, 2, 5, 10, 20 dakika sonra ve ardından her 30 dakikada bir kendi turuyla
  yeniden denenir (bir değişiklik bir sonraki denetimde dener ve önceki ayarlarla süren bir
  turu bitirir, hedefi kapatmak da öyle; beklemeler geri ya da ileri alınan bir saatin
  etkilemediği bir saatle sayılır; bekleyen bir yeniden deneme yeniden başlatmadan sonra da
  sürer); art arda üçüncü başarısızlıktan itibaren *archive_failing* bildirimini, sürdüğü
  sürece en fazla günde bir kez, gönderir. En eski kayıtları gitmek üzere olan bir hat (en eski
  segmenti bir hedefin almadığı kayıtları tutuyor ve hat boyutuna iki segmentten az kalmış ya
  da veri diski, tüm hatların en eski segmentlerinin silindiği geçmiş tabanına yakın)
  *archive_behind* gönderir ve zamanlamadan bağımsız olarak hemen yükleme yapar. Bir hattın
  gönderilmeden sildiği kayıtlar bir sonraki denetimde sayılır (hedefin durumu: *kayıt
  gönderilmeden silindi*; `ser2net_archive_missed_records_total`) ve *archive_behind* ile
  bildirilir, sonra bir sonraki dosyada belirtilir (bir `.sha256` satırı ve bir metin
  dosyasının ilk satırı) ve hattın geçmişine bir boşluk kaydı olarak yazılır. Sayı ve hangi
  kayda kadar sayıldığı `data/history/archive-missed.json`'da tutulur: yeniden başlatma aynı
  kayıtları ne yeniden sayar ne yeniden bildirir. Hedefin uyarısı, yeniden başlatmadan sonra
  da, bir admin yanındaki *Onayla*'ya basana kadar kalır (denetim kaydına onaylanan sayıyla
  `archive_missed_ack` olarak yazılır; sonraki bir yükleme onu kaldırmaz, kayıtlar yine
  kayıptır). Sayı durumda ve metrikte kalır; bir sonraki silinme uyarıyı kendi sayısıyla
  yeniden gösterir ve hemen *archive_behind* ile bildirilir. Bir sunucunun yanıtı duruma ve
  bildirimlere yalnızca sınıflandırılmış olarak girer (reddedildi, yanıt yok, bir FTP yanıt
  kodu, bir HTTP durumu, bir S3 hata kodu), hiçbir zaman sunucunun kendi metniyle.
- **Hedefte:** her dosya önce geçici bir adla yazılır (`.<ad>.<belirteç>.part`, WebDAV'da
  `.<ad>.<belirteç>.tmp`, çünkü Nextcloud `.part`'ı reddeder; bu düğümden o dosyanın her
  denemesi için aynıdır; hiçbir şeyi değiştirmeden yerine yeniden adlandırılır; S3 nesneleri
  zaten bütün olarak görünür) ve yanına bir **`<dosya>.sha256`** konur: `sha256sum -c
  <dosya>.sha256`'nın denetlediği biçimde SHA-256'sı, ardından açıklama satırları: hat,
  dosyadaki kayıtlar ve zamanlar, biçimi, yükleme anındaki hattın **zincir başı** (denetim
  kaydındaki `history_anchor`'ın bağımsız bir kopyası: `ser2netweb history verify --anchor
  "<chain head: sonrasındaki metin>" data/history/<hat>` hatta o zamandan beri neyin
  kesildiğini ya da değiştiğini bulur) ve arşivlenmeyen kısım. Gönderilemeyen bir `.sha256`
  (reddedildi ya da ser2netweb tam o sırada durduruldu) sonraki turlarda yeniden denenir; ne
  diğer hatlar ne de yedekler onu bekler. **ser2netweb oradaki hiçbir dosyayı silmez ya da
  üzerine yazmaz**: alınmış bir ad `-2`, `-3` … alır; hedefin boyutunu sınırda tutmak hedefe
  kalmıştır (bir yaşam döngüsü kuralı, bir temizlik işi). Başarısız bir denemenin bıraktığı
  geçici dosyanın üzerine aynı dosyanın sonraki denemesi yazar; adının alınmış olduğu anlaşılan
  bir geçici dosya silinir (yalnızca belirtecinin işaretlediği, bu düğümün kendi geçici
  dosyaları silinir).
- **Dosya adları:** şu alanlarla bir şablon: `{node}` (bu düğümün adı), `{host}`, `{line}`
  (eşlemenin ya da hattın adı), `{line_id}`, `{port}` (seri port, `ttyUSB0`, ya da CAN kanalı),
  `{tcp}` (bir eşlemenin TCP portu), `{kind}` (`mapping` ya da `can`), `{date}` (`2026-12-13`),
  `{time}` (`095800`), `{start}` ve `{end}` (ilk ve son kayıt, `20261213-095800`),
  `{date:<strftime>}` (`{date:%Y/%m}` iki klasör oluşturur), `{utc_date}`, `{utc_time}`,
  `{seq}` (dosyanın bu hedef ve hat için numarası, `000042`) ve `{ext}` (`log`, `csv.gz`,
  `zip` …); serbest metin, alt klasörler için `/`. Bir ad her zaman biçiminin uzantısıyla
  biter (şablon onunla bitmiyorsa `.{ext}` eklenir). Zamanlar bu düğümün yerel saatidir (UTC
  için `utc_*` alanları). Her yerde güvenli olmayan karakterler `_` olur (`..` ve Windows'un
  ayrılmış adları da); uzunluklar UTF-8 bayt olarak sayılır (bir alanın metni en fazla 64, bir
  klasörün adı 240, bir dosyanınki 200: daha uzun bir adın ortası çıkarılır, başı, zamanları
  ve uzantısı kalır). Form, adın şu an ne olacağını gösterir. Varsayılan:
  `{node}/{line}/{date}/{line}_{port}_{start}_{end}.{ext}`.
- **Yapılandırma yedekleri:** bir hedef yapılandırmayı da alabilir (`config.json`, her
  değiştiğinde; indirilen bir yedekte olduğu gibi oturum anahtarı `secret_key` olmadan),
  **yalnızca şifrelenmiş olarak**: önce bir **yedek parolası** belirleyin (en az 10 karakter).
  scrypt onu birbirinden bağımsız iki anahtara dönüştürür (HKDF): bir X25519 anahtar çifti ve
  bir kimlik doğrulama anahtarı. ser2netweb **açık anahtarı ve kimlik doğrulama anahtarını**
  saklar, parolayı unutur: her yedek açık anahtara şifrelenir (her biri için yeni bir X25519
  anahtarı, `age` gibi); AES-256-GCM anahtarı kimlik doğrulama anahtarından da türetilir,
  başlığın tamamı bağlanır; yedek `{node}/config/{node}_config_<UTC tarih>_<UTC
  saat>.json.enc` olarak (anahtarları adlandıran ama hiçbirini tutmayan `.sha256`'sıyla)
  gönderilir. Böylece ne bu düğüm ne de yapılandırmasının bir kopyası (`config.json`,
  `backups/`, indirilen bir yedek) bir yedeğin şifresini çözebilir, bir hedefteki yedekleri
  okuyabilen biri de (her başlık açık anahtarı gösterir) çözülebilen bir yedek üretemez.
  **Bir yedeği yalnızca parola çözer**: onu yedeklerden ayrı, güvenli bir yerde saklayın (bir
  parola yöneticisi, mühürlü bir zarf); o olmadan kimse, ser2netweb de, bir yedeği okuyamaz.
  Her yedeğin başlığı düğümü (`instance_id`), ne zaman yapıldığını ve numarasını (düğümün
  yedeklediği her `config.json` değişikliğinde büyür, saniye olarak Unix zamanından hiç küçük
  olmaz, böylece hiç baştan başlamaz) doğrulanmış olarak taşır; böylece
  daha yeni bir adla konmuş eski bir yedek ayırt edilir:

  ```bash
  ser2netweb backup decrypt node-a_config_2026-12-13_095800.json.enc   # parolayı sorar
  ser2netweb backup decrypt DOSYA.json.enc -o config.json --passphrase-file parola.txt
  # → config.json: …, backup #1797155880 of node 4157e0c2a1b9d3f0, made 2026-12-13T10:58:00+01:00
  #   (aynı düğümün daha sonra yapılmış bir yedeği yanındaysa bir NOTE da)
  ```

  Parolayı değiştirmek iki anahtarı da yeniler ve yapılandırmayı onlarla yeniden gönderir
  (önceden gönderilen yedekler eski parolayla açılmaya devam eder); kaldırmak her hedefin
  yedeklerini durdurur. Bir yapılandırma yedeği, hedefe ulaşılabildiği her zaman gider, her hat
  başarısız olduğunda da. Yerel bir yedeği geri yüklemek (Ayarlar → Yapılandırma yedekleri)
  arşiv hedeflerini ya da yedek parolasını, trafik geçmişi ayarları işaretli olsa bile, hiçbir
  zaman geri getirmez: oldukları gibi kalırlar.
- **Kimlik bilgileri** (parolalar, özel anahtarlar ve parolaları, S3 gizli anahtarları)
  `config.json`'da oradaki diğer sırlar gibi tutulur; hiçbir sayfada gösterilmez, REST API
  tarafından yanıtlanmaz (biri belirlenmişse `********`; birini boş bırakan bir form ya da PUT
  onu korur) ve hiçbir loga yazılmaz. **Saklanan bir sır yalnızca kaydedildiği hedefe gider:**
  tür, sunucu, port, URL, hesap, klasör, kova, bölge, CA dosyası, *Bu ağa güveniyorum* ya da
  *Hizmet hesabıyla kimlik doğrula* değiştiğinde — formda, REST API'de ya da formun
  *Bağlantıyı sına*'sında — saklanan her sır yeniden yazılmalıdır. *Bağlantıyı sına* bağlanır,
  oturum açar ve klasörü denetler (yoksa oluşturur; hiçbir dosya yazmaz); her admin için
  dakikada en fazla 6 sınama. Onaylanmış bir SFTP ana makine anahtarı değiştiğinde de sırlar
  yeniden yazılmalıdır. Bir hedefin her değişikliği, her sınama, onaylanan bir ana makine
  anahtarı, parola, *Şimdi yükle* ve *Onayla* denetim kaydındadır (`archive_add`,
  `archive_change`, `archive_delete`, `archive_test`, `archive_host_key`, `archive_passphrase`,
  `archive_upload`, `archive_missed_ack`).
- **Metrikler:** hedef başına `ser2net_archive_up`, `ser2net_archive_failures`,
  `ser2net_archive_last_success_timestamp_seconds`, `ser2net_archive_files_total`,
  `ser2net_archive_uploaded_bytes_total`, `ser2net_archive_missed_records_total`; hedef ve hat
  başına `ser2net_archive_unsent_bytes` ve `ser2net_archive_behind`.
- **REST API:** `/api/v1/history/archive` (özellik `history-archive`): hedefleri ve
  durumlarını bir admin token'ıyla okuma; bir hedefi değiştirmek, sınamak ya da çalıştırmak
  yalnızca bir adminin web oturumuyla olur, hiçbir token yapamaz. Bkz. [REST API](rest-api.md).

---

**Sonraki:** [REST API](rest-api.md) · **İlgili:** [Trafik geçmişi](traffic-history.md) · [Yapılandırma & durum dosyaları](configuration.md)
