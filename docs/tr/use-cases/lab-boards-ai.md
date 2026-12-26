---
title: "Laboratuvar kartları: insanlar, asistanlar, test düzeneği"
description: "Laboratuvardaki geliştirme kartlarını ser2netweb ile paylaşın: tarayıcıda konsol, tek karta sınırlı bir yapay zekâ asistanı, gece testi ve önceliği olan insanlar."
---

**🌐 [Türkçe](lab-boards-ai.md) · [English](../../use-cases/lab-boards-ai.md)**

# Laboratuvar kartları: insanlar, yapay zekâ asistanları ve test düzenekleri

Amaç: bir laboratuvarın geliştirme kartları tek bir bilgisayara bağlıdır. Geliştiriciler konsollarını
tarayıcıda kullanır, Claude Code gibi bir yapay zekâ asistanı bir kartta yardım eder ve ötekilere
ulaşamaz, bir test düzeneği de her gece kayıtlı bir diziyi çalıştırır. Bir insan her kartı istediği an
devralabilir.

## Gerekenler

- Adaptörlerin bağlı olduğu bilgisayarda ser2netweb 3.14.0 ya da yenisi, web arayüzü açık (bkz.
  [USB seri cihazı ağda paylaşma](share-serial-port.md), 1–2. adımlar).
- Kart başına bir USB-seri adaptör. Uzaktan sıfırlanacak kartta DTR ya da RTS reset girişine bağlı
  olmalıdır; USB konnektörlü geliştirme kartlarının çoğunda öyledir.
- Operatör olan bir hesap, bir kez de bir admin.
- MCP konuşan ve bu bilgisayara ulaşabilen bir bilgisayarda çalışan bir asistan.

## Adımlar

1. **Her karta bir eşleme;** adı kartın adı olsun: `lab-1`, `lab-2`, … ([konsol
   sunucusundaki](console-server.md) gibi). Karta yalnızca tarayıcı ve asistanlar ulaşacaksa
   `127.0.0.1`'i dinlesin; yoksa **İzin verilen istemci IP’leri**'ni girin ki token'ın sınırları TCP
   portundan dolaşılmasın.
2. **Sıfırlamayı kaydedin:** eşleme formunda *Veri işleme → DTR / RTS eylemleri*; örneğin adı `Reset`,
   adımları `dtr on, 100 ms, dtr off`. Konsolun **DTR / RTS** menüsünden bir kez uygulayıp kartın
   açılışını izleyin.
3. **Testi bir dizi olarak kaydedin:** konsolun **Komutlar** panelinde, bu eşleme için: `Reset`'i
   uygula, `login:` bekle, komutları gönder, yanıtları doğrula. Parametreleri varsa onlara seçenekler,
   bir tür ya da bir desen verin: her metin olabilen bir değer kendi komutunu da taşıyabilir.
4. **Asistanların bağlanmasına izin verin** (bir admin): *Ayarlar → Yapay zekâ asistanları (MCP)*. *Ayarlar
   → Web arayüzü erişimi* altında giriş zorunlu kalsın; yoksa sayfaya ulaşan herkes istekleri onaylayabilir.
5. **Token'ları oluşturun:** *Ayarlar → Asistan token'ları → Yeni asistan token'ı…*

    | Token | Hatlar | Haklar | Bitiş |
    |---|---|---|---|
    | `claude-lab-1`, o kartta çalışan geliştiriciden | `lab-1` | hazır seçim **Üzerinde çalışsın (sıfırlama sorar)** | 30 gün sonra |
    | `claude-reference`, herkesin karşılaştırma yaptığı kart için | `lab-2` | hazır seçim **Yalnız kayıtlı diziler** | 30 gün sonra |
    | `night-test`, bir adminden, *Sahibi: hesapsız* | `lab-2`, `lab-3` | *Oku*, *Çalıştır* | 365 gün sonra |

6. **Asistanı** token'ı bir ortam değişkeninde tutarak **bağlayın:** [Claude Code, Cursor, VS
   Code](../kilavuz/ai-lab.md#tokenı-ortam-değişkeninde-tutma). Hangi kartın hangisi olduğunu söyleyin
   ([bir örnek](../kilavuz/ai-lab.md#asistana-ne-söylemeli)).
7. **Test düzeneği diziyi** REST API ile **çalıştırsın.** Yanıt biten iştir; 60 saniyede bitmediyse
   süren iş döner ve düzenek onu sorgulamayı sürdürür:

    ```bash
    curl -X POST -H "Authorization: Bearer $RIG_TOKEN" -H "Content-Type: application/json" \
      -d '{"item":"<dizi kimliği>","mapping":"<lab-3 kimliği>"}' \
      "http://HOST:8080/api/v1/console/run?wait=60"
    ```

## Çalıştığını denetleyin

- Asistana hangi hatları kullanabildiğini sorun: yalnızca `lab-1` der.
- Kartı sıfırlamasını isteyin. Üst çubuktaki **Asistanlar** bağlantısının yanındaki sayı bir işlemin
  yanıtınızı beklediğini gösterir; **Bir kez izin ver** deyince kart açılır, `lab-1`'in konsolu bunu
  canlı gösterir.
- Asistan çalışırken o konsola bir şey yazın. Sonraki çağrısı reddedilir ve asistan kartın başında
  sizin olduğunuzu söyler.
- **Asistanlar** sayfası kimin nerede çalıştığını ve son işlemleri listeler. *Trafik geçmişi* asistanın
  gönderdiklerini *AI: ad* ile işaretler; bir test çalıştırması dökümüyle birlikte bir iştir.

## Sınırlar

- **Bir hattı aynı anda bir kişi kullanır.** Kart bir asistanda ya da testteyken diğerleri bekler; test
  düzeneği `409` ile hattın kimde olduğunu ve kaç saniye sonra yeniden deneyeceğini öğrenir.
- **Güç anahtarı yoktur:** reset girişinin işe yaramayacağı kadar takılmış bir karta bir insanın
  gitmesi gerekir.
- **Asistan flash'a yazamaz:** MCP ile dosya aktaramaz. Bunu bir insan konsoldan ya da bir betik
  operator token'ıyla REST API üzerinden yapar.
- LAN cluster'daki **başka bir bilgisayara bağlı kartlar** için o ser2netweb'in token'ı gerekir.
- **Asistanın okudukları modelini çalıştıran şirkete gider.** Gizlilik sözleşmesi kapsamındaki kartlar
  için önce izin alın ([güvene kalanlar](../kilavuz/ai-lab.md#güvene-kalanlar)).

## Başvuru

- [Laboratuvarda yapay zekâ asistanları](../kilavuz/ai-lab.md) · [Yapay zekâ asistanları (MCP)](../kilavuz/ai-assistants.md)
- [Konsol komutları ve diziler](../kilavuz/console.md) ·
  [DTR, RTS ve sıfırlama desenleri](../kilavuz/console.md#dtr-rts-ve-sıfırlama-desenleri)
- [REST API: asistan token'ları](../kilavuz/rest-api.md#asistan-tokenları) ·
  [Güvenlik](../kilavuz/security.md)
