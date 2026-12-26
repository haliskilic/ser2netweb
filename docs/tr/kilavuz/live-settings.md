---
title: "Canlı ve varsayılan ayarlar"
description: "Bir eşlemenin ya da CAN hattının değişikliği hemen çalışır ve varsayılan olarak kaydedilene kadar canlıdır; yeniden başlatma varsayılana döner. Korumak, geri almak."
---

**🌐 [Türkçe](live-settings.md) · [English](../../user-guide/live-settings.md)**

# Canlı ve varsayılan ayarlar

Bir eşlemenin ya da CAN hattının değişikliği hemen uygulanır ve **canlıdır**: eşleme formu,
CAN hattı formu, çalışan bir hattın ayar paneli, başlatma, durdurma, yeniden başlatma,
Kopyala, Sil, bir içe aktarma, bir küme düğümünün uzaktan düzenlemesi ve REST API'nin POST /
PUT / PATCH / DELETE çağrıları. `config.json` her eşlemenin ve hattın **varsayılanını**
tutar: ser2netweb'in yeniden başlayınca çalıştırdığı. Bir değişiklik **varsayılan olarak
kaydedilene** kadar yeniden başlatma (bir güncellemeninki de) varsayılana döner. Diğer bütün
ayarlar (hesaplar, token'lar, Ayarlar bölümleri, port havuzları, …) eskisi gibi hemen
kaydedilir; `config.json`'un biçimi değişmez.

- **Nerede görünür:** canlı değişikliği olan bir satırda **Canlı değişiklik** etiketi vardır
  (**Canlı eklendi**: yalnızca canlı olarak var); canlı silinen bir eşleme ya da hat,
  `config.json`'da hâlâ olduğu için listesinde gri bir **Canlı silindi** satırı olarak
  kalır. Listenin üstündeki bir uyarı bunları sayar ("Eşlemelerin 3 canlı değişikliği
  varsayılan olarak kaydedilmedi: ser2netweb yeniden başlayınca kaybolur") ve **Tümünü
  varsayılan olarak kaydet** ile **Varsayılana dön** düğmelerini sunar; panonun uyarısı CAN
  hatlarının canlı değişikliklerini de gösterir. Eşleme formu, bir CAN hattının formu ve
  sayfası **Varsayılandan farklar**ı gösterir (ayar, varsayılanı, canlı değeri; bir parola
  yalnızca değişti diye).
- **Kaydetme ve geri dönme:** her satırda **Varsayılan olarak kaydet** ve **Varsayılana dön**
  (satırın **Diğer** menüsünde: bir eşlemenin, 3.11.0'dan beri bir CAN hattının ve filo
  görünümünde bir eşin eşlemesinin; canlı silinmişse satırın kendisinde; ikisi de önce
  sorar), formlarda **Uygula** (canlı) ya da **Uygula ve varsayılan olarak
  kaydet** (ikisi birden; yeni bir kaydın formunda **Eşleme oluştur** / **CAN hattını
  oluştur** ve **Oluştur ve varsayılan olarak kaydet**; kaydetme reddedilirse değişiklik canlı
  kalır ve bildirim nedenini
  söyler). *Varsayılana dön* varsayılanı geri getirir ve çalışan hemen ona uyar: canlı
  eklenen bir eşleme silinir, canlı silinen geri gelir, adaptör ayarları canlı değiştirilmiş
  bir CAN hattı varsayılan ayarlarla yeniden başlar. Bir eşlemeyi değiştirebilen (operator)
  onu kaydedebilir ya da geri döndürebilir; bir CAN hattınınki, düzenlemeleri gibi admin
  ister (ayar paneli izin verildiğinde operator'lere açık kalır).
- **Çakışmalar:** kaydedilen ya da geri döndürülen, bir düzenlemenin uyduğu kurallara uyar
  (ser2netweb'in kendi portları, port havuzları, etkin başka bir eşlemenin kullandığı seri
  port, yönetim arayüzünün TLS anahtarı, MQTT client ID'leri ve topic'leri); tek başına
  kaydedilen, diğerlerinin varsayılanlarına da uymalıdır. A eşlemesi
  canlı olarak B eşlemesinin varsayılanının hâlâ kullandığı porta geçtiyse A'yı tek başına
  kaydetmek B'nin adıyla reddedilir: B'yi de varsayılan olarak kaydedin ya da hepsini.
  Varsayılana dönmek de diğerlerinin canlı hâllerine göre aynı şekilde denetlenir.
- **Dosyalar:** canlı bir silme, eşlemenin log ve trace dosyalarını (bir CAN hattının
  veritabanları ve oynatmalarıyla klasörünü) silme varsayılan olarak kaydedilene kadar
  korur; böylece *Varsayılana dön* onları bulur. Yalnızca canlı olarak var olan bir eşleme
  ya da hat, silinince ya da varsayılana döndürülünce dosyalarıyla gider. Bir CAN hattının
  canlı olarak ayrılan veritabanı dosyası, hattın varsayılanı onu bağladıkça kalır (REST
  yanıtında `"kept": true`) ve hiçbiri bağlamayınca gider. Süreli bir kaydın bitişi varsayılanda da
  tutulur (yeniden başlatmadan eskisi gibi sağ çıkar).
- **Yeniden başlatma, yeniden yükleme, geri yükleme, güncelleme:** yeniden başlatma
  varsayılanları çalıştırır; düşürdüğü canlı değişiklikler log'da ve denetim kaydında
  (`live_changes_dropped`) adlarıyla yazılır. `config.json`'u yeniden yüklemek (SIGHUP,
  `--reload`, *config.json'u yeniden yükle*) ve bir yedeği geri yüklemek yeni varsayılanlar
  koyar: canlı değişikliği olmayan bir eşleme ya da hat yeni varsayılanını çalıştırır,
  olan canlı değişikliğini korur (ve onu yeni varsayılana göre gösterir); varsayılanları
  korunan bir canlı değişiklikle çakışacak bir yeniden yükleme onun adıyla reddedilir. Bir
  güncellemenin *Kur*'u düşüreceği canlı değişiklikleri listeler ("N canlı değişiklik
  varsayılan olarak kaydedilmedi ve kaybolacak") ve *Yine de kur* ile devam eder;
  *Otomatik* mod yine de kurar ve log satırı kaç tanesini düşürdüğünü söyler.
- **İçe aktarma:** bir içe aktarma (Ayarlar, `POST /api/v1/import`, bir yedeğin yalnızca
  eşlemeleri) de canlıdır: yeniden başlatmadan sonra da kalması için varsayılan olarak
  kaydedin. Getirdiği port havuzları kaydedilir, eşlemelerinin önyükleyici ayarları da
  (3.9.0: bir yöneticinin içe aktarması).
- **REST API ve küme:** `GET /api/v1/live-changes`, `.../save-default`, `.../revert`
  ([REST API](rest-api.md)); filo görünümü bir eşin canlı değişikliklerini aynı düğmelerle
  gösterir (3.4.0 ya da sonrasını çalıştıran bir eş: [LAN cluster](features.md#rest-api-ve-lan-cluster)).
- **Denetim kaydı:** canlı bir düzenleme kaydını korur (`mapping_save`, `api_mapping_patch`,
  `can_bus_update`, …), ayrıntısının sonunda `(live)` ile; kaydetme ve geri dönme
  `mapping_save_default`, `mapping_revert`, `can_bus_save_default`, `can_bus_revert`,
  `live_save_all`, `live_revert_all` (REST API'ninkiler başında `api_` ile).

---

**Sonraki:** [Seri ve ağ hatlarının trafik geçmişi](line-history.md) · **İlgili:** [Değişiklik geçmişi](change-history.md) · [Kullanım](usage.md) · [REST API](rest-api.md)
