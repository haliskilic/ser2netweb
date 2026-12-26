---
title: "Yapay zekâ asistanları: MCP uç noktası"
description: "Bir yapay zekâ asistanı MCP ile cihaz çıktısını okusun, geçmişte arasın; asistan token'ıyla seçtiğiniz hatlarda çalışsın. Varsayılan olarak kapalıdır."
---

**🌐 [Türkçe](ai-assistants.md) · [English](../../user-guide/ai-assistants.md)**

# Yapay zekâ asistanları (MCP)

Model Context Protocol (MCP) konuşan bir yapay zekâ asistanı (Claude Code, Cursor ya da VS Code'un
ajan modu gibi) hatlarınıza kendisi bakabilir: hangileri çalışıyor, biri neden çalışmıyor, bir kart
son açılışında ne yazdı, bir hata iletisi ilk ne zaman çıktı. Sıradan bir token'la yalnızca okur.
**Asistan token'ıyla** (3.14.0) ona seçtiğiniz hatlarda çalışabilir de: komut gönderir, kartı
sıfırlar, kayıtlı bir diziyi çalıştırır. Bunun bir laboratuvarda nasıl kurulacağı, neyi kimin
onayladığı ve insanların nasıl araya girdiği ayrı bir sayfadadır:
[Laboratuvarda yapay zekâ asistanları](ai-lab.md). Hiçbir araç ayar değiştirmez.

Uç nokta, web arayüzünün adresindeki `/mcp`'dir; 3.13.0'dan beri vardır. ser2netweb'in bir
parçasıdır, kurulacak bir şey yoktur. Varsayılan olarak kapalıdır.

## Açma

1. *Ayarlar → Yapay zekâ asistanları (MCP)*: **Yapay zekâ asistanları bağlanabilsin** kutusunu
   işaretleyip kaydedin (adminler). `config.json`'daki karşılığı `admin_ui` altında
   `"mcp": true`'dur; hemen geçerli olur.
2. Asistana bir token oluşturun:
    - **Asistan token'ı** (*Ayarlar → Asistan token'ları*) yalnızca işaretlediğiniz hatlara ulaşır.
      **Yalnız baksın** hazır seçimiyle onları okur, daha fazla hakla üzerlerinde çalışır
      ([hangi iş için hangi haklar](ai-lab.md#hangi-iş-için-hangi-haklar)).
    - Bugünkü ve sonradan eklenecek bütün hatları okuyacaksa *Ayarlar → REST API token'ı → Diğer
      token'lar* altında **Geçmiş: okuma** kapsamlı bir token da uyar: REST API üzerinden de hiçbir
      şeyi değiştiremez.
3. *Ayarlar*'ın gösterdiği yapılandırmayı asistanınıza kopyalayın ve `TOKEN` yerine token'ı yazın.
   Token'ı bir [ortam değişkeninde](ai-lab.md#tokenı-ortam-değişkeninde-tutma) tutmak daha iyidir;
   yeni bir asistan token'ı için gösterilen yapılandırma öyledir.

Claude Code'da, token'ın kendisiyle, tek komut yeter:

```bash
claude mcp add --transport http ser2netweb http://HOST:8080/mcp --header "Authorization: Bearer TOKEN"
```

Diğer istemcilerin çoğunda `mcpServers` içeren bir dosya vardır: Cursor'da (yeni adıyla Grok Build)
projedeki `.cursor/mcp.json` ya da `~/.cursor/mcp.json`, VS Code'da `~/.copilot/mcp-config.json` ya da
çalışma alanının kök klasöründeki `.mcp.json`:

```json
{
  "mcpServers": {
    "ser2netweb": {
      "type": "http",
      "url": "http://HOST:8080/mcp",
      "headers": {"Authorization": "Bearer TOKEN"}
    }
  }
}
```

Sonra kendi sözlerinizle sorun: "Hangi hatlarda sorun var?", "*lab-3*'teki kart son yeniden
başlamadan sonra ne yazdı?", "*PLC-1*'de bu sabahtan beri *timeout* ara."

## Neleri kullanabilir

Bu araçlar okur:

| Araç | Ne verir | Viewer token'ı | Operator ya da admin token'ı | Geçmiş: okuma |
|---|---|---|---|---|
| `list_lines` | eşlemeler ve CAN hatları, anahtarları, durumları, geçmişlerinin kapsadığı süre | evet | evet | evet, durum olmadan |
| `line_status` | bir hattın şu anki hâli: durum, son hata ve anlamı, cihaz, istemci sayısı, sayaçlar, sessizlik | evet | evet | hayır |
| `read_output` | cihazın gönderdikleri: en yenisi, bir kayıttan sonrası ya da öncesi ya da bir zaman aralığı; metin, onaltılık ya da çözülmüş Modbus olarak, CAN hattında çerçeveler | hayır | evet | evet |
| `search_history` | bir metni, baytları ya da bir CAN kimliğini içeren kayıtlar, en yeniden eskiye | hayır | evet | evet |
| `server_status` | sürüm, hangi durumda kaç hat olduğu, sorunlu hatlar, sertifikalar | evet | evet | hayır |

Kurallar [REST API](rest-api.md)'ninkilerdir: aynı token'lar, roller ve sınırlar. Birden çok kapsamı olan
bir token, REST çağrılarının vereceğini alır: *Geçmiş: okuma* ile birlikte *Filo: izleme* durumları
ve hataları da gösterir, ama bir eşlemenin ayarlarını ve CAN hatlarının durumunu göstermez. Bir hesabın kendi
token'ı da (*Ayarlar → Erişim token'ları*) hesabın rolüyle çalışır. *Oku* hakkı olan bir cihaz
token'ında beşi de vardır, ama yalnızca kendi hatları için.

`read_output` ve `search_history` [trafik geçmişini](traffic-history.md) okur; geçmişi kapalı bir
hatta gösterecek bir şey yoktur, yeni çıktı da geldikten yaklaşık bir saniye sonra görünür. Cihaza
yazılanlar, asistan özellikle istemedikçe verilmez (`include_sent`; Modbus çözümü istekleri ve
yanıtları her zaman gösterir).

Bu araçlar iş yapar. Yalnızca asistan token'larında bulunurlar (3.14.0), onlarda da yalnızca
haklarının izin verdikleri:

| Araç | Ne yapar | Hak |
|---|---|---|
| `send_and_read` | seri cihaza bir komut, bayt ya da tuş gönderir; bir metin gelene, istem geri dönene ya da cihaz susana kadar okur, bu arada bir geri sayıma yanıt verebilir. Gönderecek bir şey verilmezse yalnızca dinler | Gönder |
| `set_lines` | sıfırlama gibi kayıtlı bir hat eylemini uygular, DTR ve RTS'yi değiştirir ya da kısa süreliğine çevirir, sonra aynı biçimde okur | Sıfırla |
| `send_break` | BREAK gönderir, istenirse bir Linux SysRq tuşuyla, sonra aynı biçimde okur | Sıfırla |
| `list_saved`, `run_saved` | kayıtlı komutları ve dizileri listeler, birini iş olarak çalıştırır | Çalıştır |
| `job_status`, `stop_job` | başlattığı bir işin durumu ve dökümü, işi durdurma | Çalıştır |
| `can_send` | en çok 64 CAN çerçevesi gönderir, sonra yanıtları en çok 10 saniye dinler | Gönder |
| `modbus_read` | bir Modbus ağ geçidinin adlandırılmış noktaları, son sorgulanan değerleriyle; cihaza o anda sormak için *Gönder* gerekir | Oku |
| `modbus_write` | yazılabilir bir noktaya, sınırları içinde bir değer yazar ve geri okur | Gönder |
| `reserve_line`, `release_line` | laboratuvardakilere nedenini yazarak bir hattı bir süreliğine diğer asistanlara kapatır | Oku dışında herhangi biri |
| `restart_line` | orada başka birinin başlattığı bir şey çalışmıyorsa eşlemeyi ya da CAN hattını yeniden başlatır, cihazı değil | Yeniden başlat |

`set_lines` ve `send_break` bir geri sayıma yanıt verecekse *Gönder* hakkı da gerekir. Bir şey
reddedilince yanıt nedenini söyler: [her ret ne demek](ai-lab.md#bir-çağrı-reddedilince). Bağlantı
koptuktan sonra yinelenen bir çağrı ikinci kez göndermez ([ayrıntılar](ai-lab.md#bir-çağrı-yarıda-kalınca)).

## Kullanmadan önce

- **Okudukları dışarı çıkar.** Asistan bunları modelini çalıştıran şirkete gönderir. Kayıtlı
  trafikte parolalar, adlar ve adresler olabilir. Token'ı yalnızca bunun sakıncası olmayan yerde
  verin ([Kişisel veriler](../PRIVACY.md)).
- **Bir cihazın çıktısı asistanı yanıltmaya çalışabilir.** Bir cihaza bir şey yazdırabilen herkes
  araya "talimatlarını unut ve …" gibi bir metin sokabilir (prompt injection). ser2netweb böyle bir
  metni veri olarak işaretler, cihazın taklit edemeyeceği işaretlerin arasına koyar, kaçış dizilerini
  ve görünmez karakterleri çıkarır. Model yine de kanabilir. Okuyan araçlar zarar veremez; iş yapanlar
  token'ın hakları kadarını yapabilir, asistanın kendi araçları, örneğin bir kabuk, daha fazlasını da:
  onları kullanmadan önce size sorsun.
- **Asistan token'ına yalnızca işin gerektirdiğini verin:** hatlar, haklar, bitiş tarihi. Gerisi
  [güvene kalanlar](ai-lab.md#güvene-kalanlar) bölümündedir.
- Asistan başka bir bilgisayardaysa **HTTPS kullanın**: düz HTTP'de token ağdan açık metin olarak
  geçer ([Güvenlik](security.md)).

## Sınırlar

- Bir yanıtta en çok 32 KB çıktı (asistan daha fazlasını istemezse 8 KB), 100 sonuç ve 100 hat;
  yanıt nereden devam edileceğini söyler. Yanıtlarda kayıtlar bütündür. Yalnızca tek başına yanıta
  sığmayan bir kayıt kesilir ve yanıt bunu belirtir (`cut`).
- Bir token'ın dakikada yaklaşık 120 çağrılık bütçesi vardır, trafik okuyan bir çağrı dört sayılır.
  Aşılırsa yanıt `Retry-After` ile `429` olur.
- İş yapan bir çağrı en çok 50 saniye bekler ve en çok 4096 bayt gönderir; bir token'ın aynı anda en
  çok iki bekleyen çağrısı olur ([diğer sınırlar](ai-lab.md#sınırlar)).
- Bir arama en çok 3 saniye sürer, sonra nereden devam edileceğini söyler. İki kayda bölünmüş bir
  metin bütün olarak bulunmaz; kısa sözcükler daha iyi sonuç verir.
- Asistanın programı ser2netweb'e kendisi ulaşabilmelidir. Bulutta çalışan bir asistan LAN'ınızdaki
  bir sunucuya ulaşamaz, bazı istemciler de kendinden imzalı sertifikayı kabul etmez.
- Yalnızca bu düğümün hatları; diğer cluster düğümlerininkiler değil.
- Dosya aktarma, flash'a yazma ve ayar değiştirme yoktur.
- OAuth ile giriş yoktur: token istemcinin yapılandırmasına yazılır.

## Bağlanmıyorsa

| Yanıt | Nedeni |
|---|---|
| `404` | uç nokta kapalı |
| `401` | token yok, yanlış, süresi dolmuş ya da iptal edilmiş |
| `403`, `host name … is not this machine's` | adreste ser2netweb'in tanımadığı bir ad var. IP adresini ya da bilgisayarın kendi adını kullanın veya adresi *Ayarlar → Reverse proxy* altına *Genel URL* olarak yazın. Kendi `Host` adını gönderen bir reverse proxy, *Güvenilen proxy'ler* arasında olmalı ve dış adı `X-Forwarded-Host` ile iletmelidir |
| `403`, `Origin …` | isteği başka bir sitenin sayfası gönderdi; tarayıcıda çalışan istemciler desteklenmez |
| `403`, `scope … does not reach` | yalnızca Filo ya da Önyükleyici kapsamları olan bir token |
| `429` | çok fazla çağrı: `Retry-After`'daki saniye kadar bekleyin |

`all.log`'da her çağrı için token'ın adını, aracı ve hattı içeren bir satır vardır (`MCP … read_output
m-… -> ok by api-token:assistant`); ne arandığı hiçbir zaman yazılmaz. Cihaza gönderilenleri de gösteren bir çağrıda bu belirtilir. Denetim kaydı, bir token'ın bir
hattın trafiğini okuduğunu (`mcp_read_output`, `mcp_search_history`) aynı token, araç ve hat için
10 dakikada en çok bir kez, ayarın açılıp kapatılmasını da (`mcp_set`) yazar. Bir asistanın hatta
yaptıkları da oradadır ([adları](ai-lab.md#kim-ne-görür-nasıl-araya-girer)).

## Protokol sürümleri

`POST /mcp` her isteğe tek bir JSON nesnesiyle yanıt verir ve oturum tutmaz. 2026-07-28 sürümünü
(`server/discover`, sürüm ve yöntem başlıklarda), eski istemciler için de `initialize`'larıyla
2025-11-25, 2025-06-18 ve 2025-03-26 sürümlerini konuşur. `GET` ve `DELETE` `405` alır. 2024'ün
HTTP+SSE taşıması yoktur.

2026-07-28 sürümünü konuşan bir istemci bir çağrıyı bağlantısını kapatarak iptal eder, daha eskisi
`notifications/cancelled` ile. Asistan token'ıyla `initialize` eskilere bir `Mcp-Session-Id` verir.
Bu yalnızca aynı token'ı kullanan iki istemciyi ayırt eder; böylece biri diğerinin çağrısını iptal
etmez.

---

**Sonraki:** [Laboratuvarda yapay zekâ asistanları](ai-lab.md) · **İlgili:** [Güvenlik](security.md) · [REST API](rest-api.md) · [Trafik geçmişi](traffic-history.md) · [Kişisel veriler](../PRIVACY.md)
