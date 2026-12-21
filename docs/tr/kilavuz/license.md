---
title: "Lisans: AGPL-3.0 ya da ticari; testler"
description: "ser2netweb çift lisanslıdır, AGPL-3.0 ya da ticari lisans: üçüncü taraf lisansları, değiştirilmiş sürümün Kaynak kod bağlantısı ve test takımı."
---

**🌐 [Türkçe](license.md) · [English](../../user-guide/license.md)**

# Lisans

ser2netweb'in lisansları ve testlerinin nasıl çalıştırıldığı.

ser2netweb **çift lisanslıdır**:

- **Açık kaynak — [GNU AGPL-3.0](../../../LICENSE):** kullanmak, incelemek, değiştirmek ve paylaşmak serbesttir. Dağıtırsan ya da değiştirilmiş bir sürümü ağ servisi olarak çalıştırırsan, tüm kaynak kodunu AGPL-3.0 ile sunman gerekir.
- **Ticari lisans:** AGPL-3.0 yükümlülükleri olmadan kapalı kaynak ürün, cihaz ya da SaaS için — bkz. [COMMERCIAL_LICENSE.md](../../../COMMERCIAL_LICENSE.md) veya **mail@haliskilic.com.tr**.

Birlikte gelen üçüncü-taraf bileşenler kendi lisanslarını korur — bkz. [`THIRD-PARTY-NOTICES.md`](../../../THIRD-PARTY-NOTICES.md);
binary'deki tam metinler: `ser2netweb --licenses`. LGPL lisanslı ldap3 binary'de kaynak
dosyaları olarak durur; `SER2NETWEB_LIB_OVERRIDE=<klasör>` ile başka bir sürümü yüklenebilir.
Güvenlik açığı bildirimi: [SECURITY.md](../../../SECURITY.md).

Web arayüzünün her sayfası lisansla ve bir **Kaynak kodu** bağlantısıyla biter (giriş
yapılmışsa sürümle ve **Lisanslar** sayfasıyla da: bu kopyanın taşıdığı lisans metinleri —
LICENSE, NOTICE, ticari lisans ve üçüncü taraf bildirimleri, bir binary'de ise onun
`THIRD-PARTY-LICENSES.txt`'i). Başkalarının ağ üzerinden kullandığı değiştirilmiş bir sürüm
onlara kendi kaynak kodunu sunmalıdır (AGPL-3.0 13. madde): bağlantıyı `SER2NETWEB_SOURCE_URL`
ile ona yöneltin (`https://git.example.com/bizim-ser2netweb`; http(s) adresi olmayan bir değer
kullanılmaz, açılışta uyarı verilir).

Katkılar memnuniyetle karşılanır! İlk pull request'inde tek seferlik bir [Katkıcı Lisans Sözleşmesi (CLA)](https://gist.github.com/haliskilic/7a7fdcd355f54d1db6943959d7b76823) imzalaman istenir; katkının telif hakkı sende kalır.

Telif © 2026 Halis KILIÇ.

## Test

Birleşik test koşucusu — taşınabilir (donanımsız, socat'sız) takım her işletim
sisteminde çalışır:
```bash
python3 tests/run_all.py            # taşınabilir takım (Windows + Linux)
python3 tests/run_all.py --socat    # + socat tabanlı veri-yolu testleri (Linux)
python3 tests/run_all.py -v         # geçen testlerin çıktısını da göster
python3 tests/run_all.py -j 4       # aynı anda 4 dosya (-j auto: CPU başına bir); makineyi
                                    # yalnız isteyen dosyalar sonda tek başına çalışır
```
socat (Linux) ile sanal seri portlar kullanılır; donanım gerekmez, tek dosyalar doğrudan da
çalışır (`python3 tests/web/test_rest_api.py`). Tarayıcıdaki yerleşim testi, yarı-açık TCP testi,
standalone binary testi, CI'ın neleri koştuğu ve geliştirme ortamı:
[CONTRIBUTING.md](../../../CONTRIBUTING.md).

---

**İlgili:** [Kurulum & Çalıştırma](install.md) · [CONTRIBUTING](../../../CONTRIBUTING.md)
