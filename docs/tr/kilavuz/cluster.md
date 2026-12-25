---
title: "LAN cluster: imzalı istekler, yükseltme"
description: "Bir ser2netweb LAN cluster'ının düğümleri birbirine nasıl güvenir (ortak anahtar, imzalı istekler ve yanıtlar) ve küme düğüm düğüm nasıl yükseltilir."
---

**🌐 [Türkçe](cluster.md) · [English](../../user-guide/cluster.md)**

# LAN cluster

Bir LAN cluster'ın düğümlerinin birbirine nasıl güvendiği ve kümenin nasıl yükseltildiği.

- **İmzalı istekler:** düğümler arasındaki her istek cluster anahtarıyla (ondan türetilen
  bir anahtarla) imzalanır — yöntem, yol, gövde, iki düğümün kimliği, zaman ve tek
  kullanımlık bir nonce — her yanıt da öyle. Bu düğümler arasında anahtarın kendisi hiç
  gönderilmez, ağda yakalanan bir istek (aynı ya da başka bir düğüme) yeniden gönderilemez
  ve bir yanıt değiştirilemez. Düğümlerin saatlerinin aynı olması gerekmez: bir düğüm her eşin saatini
  onun imzalı beacon'larından ve yanıtlarından öğrenir. Reddedilen istekler adres ve
  değişiklik başına bir kez loga (`cluster: refused …`) ve denetim kaydına
  (`cluster_auth_failed`) yazılır.
- **İşlemi kim yaptı:** uzaktan başlat/durdur/yeniden başlat ya da düzenleme iki düğümün de
  denetim kaydına yazılır: tarayıcının giriş yaptığı düğümde kullanıcının adıyla, değişen
  düğümde `cluster-peer:DÜĞÜM/KULLANICI` olarak — gönderen düğümün adı (kurulum adı, yoksa
  host adı; boşluk ve `/` olmadan) ve kullanıcısı, o düğümün imzalı istekte bildirdiği gibi (cluster anahtarına sahip bir düğümün beyanı,
  değişen düğümün bir hesabı değil). 2.8.1 ya da daha eski bir düğümden gelen istek
  `cluster-peer` olarak kalır.
- **Eski düğümler (eski kimlik doğrulama):** 2.8.0 ya da daha eski sürümle çalışan
  düğümler yalnızca ham anahtarı bilir ve onu her istekte gönderir. *Eski kimlik doğrulama*
  işaretliyken (Ayarlar → LAN cluster; kademeli yükseltmede filo bölünmesin diye varsayılan
  olarak açık) bir düğüm bu anahtarı kabul eder ve yalnızca o düğümlerle kullanır: beacon'ı
  daha eski olduğunu söyleyenler (beacon'ın bildirdiği adreste) ve imzalı bir isteği eski
  sürümlerin yaptığı gibi reddeden manuel eşler (imzalı bir isteğe yanıt vermiş bir eş asla).
  LAN adresini bildirmeyen eski bir düğüm (varsayılan rota yok: beacon'ı 127.0.0.1 diyor) diğer
  düğümlerden ancak orada manuel eş olarak eklenince yönetilir; filo görünümü bunu belirtir.
  Filo görünümü bu düğümleri **imzasız anahtar** etiketiyle gösterir ve bir uyarıda listeler.
  **Tüm düğümler yükseltilince bu işareti her düğümde kaldırın.**
- **Anahtar:** ağdaki herkes zayıf bir anahtarı beacon'lardan çevrimdışı tahmin etmeyi
  deneyebilir; anahtar ise bir düğüme diğer tüm düğümlerin eşlemelerini başlatma, durdurma ve
  değiştirme yetkisi verir: en az 16 rastgele karakter kullanın (*Yeni anahtar üret ve
  kaydet* bir tane üretir ve bir kez gösterir). Ayarlar sayfası kayıtlı anahtarı hiç
  göstermez; boş bırakılan alan anahtarı korur.
- **Anahtarı değiştirmek:** *planlı* — her düğümde yeni anahtarı girin (ya da birinde üretip
  kopyalayın), *mevcut anahtarı 7 gün daha kabul et* işaretli kalsın; henüz değiştirilmemiş
  düğümler çalışmayı sürdürür ve filo görünümünde **önceki anahtar** etiketiyle görünür. Tüm
  düğümlere girilince her birinde *Önceki anahtarı artık kabul etme*'yi işaretleyin. Tek bir
  önceki anahtar tutulur: yeni anahtarı kullanan başka bir düğüm görülmeden anahtar yeniden
  değiştirilirse (kopyalanmadı, çift tıklama) değiştirilen değil, diğer düğümlerde hâlâ
  bulunan anahtar kabul edilmeye devam eder.
  *Sızdıysa* — *kabul et* işaretini kaldırın, böylece eski anahtar hemen reddedilir, ve
  anahtarı her düğümde değiştirin; o zamana kadar filo görünümü değiştirilmemiş düğümler için
  **cluster anahtarı reddedildi** gösterir, bir uyarı da farklı bir anahtarla yayın yapan
  düğümleri listeler. Yalnızca manuel eşlerin kullanıldığı yerlerde *Diğer düğümleri
  otomatik bul (UDP broadcast)* kapatılabilir.

## Kümeyi yükseltme

- **Önce her düğümü yükseltin, sonra düğümler arasında düzenleyin.** Bir düğüm başka bir
  düğümün eşlemesini kendi formuyla düzenler; bu yüzden iki sürümden birinde olmayan bir ayar
  bu yolla düzenlenemez. 2.9.0'dan itibaren filo görünümü **daha eski sürüm** ya da **daha
  yeni sürüm** çalıştıran bir eşi etiketler, sürümler farklı olduğu sürece bir uyarı onları
  listeler, böyle bir eşin düzenleme formu bunu söyler ve eski bir eşin saklamadığı ayarları
  göstermez; bir eşe yalnızca sürümünün yapabildikleri sunulur (2.6.0'dan önce: yalnızca
  izleme; 2.6.0: başlat, durdur, yeniden başlat, düzenleme yok; 3.4.0'dan önce: canlı ve
  varsayılan ayar yok, değişiklikleri hemen kaydedilir ve *Varsayılan olarak kaydet* ya da
  *Varsayılana dön* sunulmaz).
- **3.4.0'dan eski bir düğüm bir 3.4 düğümünü düzenlerken:** onun bir 3.4 düğümünün
  eşlemesini uzaktan düzenlemesi, başlatması, durdurması ya da yeniden başlatması o düğümde
  canlıdır: eski düğüm "kaydedildi" der, ama orada biri onu varsayılan olarak kaydetmezse
  (panosundan ya da bir 3.4 düğümünün filo görünümünden) değişiklik 3.4 düğümü yeniden
  başlayınca kaybolur. Önce eski düğümleri yükseltin.
- **Eski düğümlerden gelen düzenlemeler:** 2.9.0 düğümü, eski bir düğümün formunun
  gönderemediği her ayarı korur; örneğin MQTT client ID'si (2.9.0'dan önce alanı yok), USB
  kimliği ve Modbus noktalarının `writable` değeri (2.8.0'dan önce), RS-485 (2.6.1 / 2.6.2)
  ve bu sürümün ayarları (veri yok alarmı, MQTT TLS, noktaların seçenekleri, birim
  yönlendirme …). Eski bir
  düğümü düzenlerken o düğümün kendi trace yolunu değiştirmeden geri gönderir; formunun Modbus
  gateway için göstermediği ayarları da (banner, close-on dizgisi, istemci tamponu) gönderir.
- **Yayınlanmış sürümler değişmez:** 2.9.0'dan önceki bir düğüm**den** 2.9.0'dan önceki
  başka bir düğüm**e** yapılan düzenleme hep kaybettiğini kaybeder (böyle her düzenleme MQTT
  client ID'sini siler; 2.7 düğümünün düzenlemesi bir 2.8 düğümünün Modbus noktalarındaki
  `writable` işaretlerini siler). Önce o düğümleri yükseltin, o zamana kadar eşlemelerini
  düğümün kendisinde düzenleyin.
- **Sıra:** düğümleri birer birer yükseltin; *Eski kimlik doğrulama* açıkken (varsayılan)
  2.8.0 ya da daha eski düğümler sonuncusu yükseltilene kadar çalışmaya devam eder; ardından
  bu işareti her düğümde kaldırın (yukarıdaki LAN cluster bölümüne bakın).

---

**Sonraki:** [Servis olarak çalıştırma](service.md) · **İlgili:** [Güvenlik](security.md) · [Güncellemeler](updates.md) · [Otomatik ve filo güncellemeleri](fleet-updates.md)
