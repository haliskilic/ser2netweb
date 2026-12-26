---
title: "Microsoft 365 üzerinden parolasız bildirim e-postası"
description: "Bildirim e-postalarını posta kutusu parolası yerine bir uygulama kaydıyla Microsoft 365 üzerinden gönderme: Entra ID, Exchange, Ayarlar, hatalar ve sınırlar."
---

**🌐 [Türkçe](alert-mail.md) · [English](../../user-guide/alert-mail.md)**

# Microsoft 365 üzerinden bildirim e-postası

Microsoft 365, SMTP için parolayla girişi Ocak 2027 sonundan itibaren adım adım kapatıyor
(tarihler [Özellikler](features.md#bildirimler) sayfasında). ser2netweb 3.13.0'dan beri bildirim
e-postalarını parolasız gönderebilir: kuruluşunuzun Microsoft Entra ID'sinde kayıtlı bir
**uygulama** kısa ömürlü bir erişim anahtarı (token) alır ve `smtp.office365.com`'a bununla, tek
bir posta kutusu adına giriş yapar.

Bir kez bir Microsoft 365 yöneticisi (uygulamanın onayı ve Exchange Online PowerShell için) ve
gönderimin yapılacağı bir posta kutusu gerekir; `alerts@contoso.com` gibi paylaşılan bir posta
kutusu da olur.

## 1. Uygulamayı kaydedin

[Microsoft Entra yönetim merkezinde](https://entra.microsoft.com):

1. **Entra ID → App registrations → New registration**: herhangi bir ad, *Accounts in this
   organizational directory only*, redirect URI yok.
2. Uygulamanın **Overview** sayfasından **Application (client) ID** ve **Directory (tenant)
   ID** değerlerini not edin.
3. **API permissions → Add a permission → APIs my organization uses → Office 365 Exchange
   Online → Application permissions**: **SMTP.SendAsApp**'i işaretleyip ekleyin, sonra **Grant
   admin consent**'e basın.
4. **Certificates & secrets → New client secret**: **Value** değerini hemen kopyalayın (yalnızca
   bir kez gösterilir; *Secret ID* başka bir şeydir) ve ne zaman biteceğini not edin.

## 2. Uygulamaya tek bir posta kutusu için izin verin

İzin tek başına kimsenin adına göndermeye yetmez: Exchange uygulamayı tanımalı ve ona posta
kutusu için izin vermelidir. **Entra ID → Enterprise applications** altında uygulamayı açıp
**Object ID** değerini kopyalayın (App registrations altında görünen değil: onunla giriş
başarısız olur). Sonra Exchange Online PowerShell'de:

```powershell
Install-Module -Name ExchangeOnlineManagement
Connect-ExchangeOnline -Organization <tenant ID>

New-ServicePrincipal -AppId <application ID> -ObjectId <enterprise application'ın object ID'si>
Get-ServicePrincipal | Format-List   # Identity değeri: sonraki satır için
Add-MailboxPermission -Identity "alerts@contoso.com" -User <Identity> -AccessRights FullAccess

# bu posta kutusu için SMTP ile giriş (Authenticated SMTP) açık
Set-CASMailbox -Identity "alerts@contoso.com" -SmtpClientAuthenticationDisabled $false
```

Uygulama yalnızca bu yolla izin verilen posta kutuları adına gönderebilir. Entra ID'nin
**security defaults** ayarını kullanan kuruluşlarda SMTP ile giriş, uygulamalar için de, tümüyle
kapalıdır: orada bunun yerine bir webhook (örneğin Teams) ya da bir posta relay'i kullanın.

## 3. ser2netweb'e girin

*Ayarlar → Bildirimler → E-posta* (yöneticiler):

| Alan | Değer |
|---|---|
| **Alıcılar** | alıcılar |
| **Gönderen** | posta kutusu: `alerts@contoso.com` ya da `Gateway <alerts@contoso.com>` |
| **Gönderme yöntemi** | *Parolasız Microsoft 365* |
| **Kiracı kimliği (tenant ID)** | Directory (tenant) ID ya da kuruluşun bir alan adı |
| **İstemci kimliği (client ID)** | Application (client) ID |
| **İstemci gizli anahtarı (client secret)** | client secret'ın değeri (Value) |

Sonra *Kaydet ve test gönder*. Daha önce kullanılan posta sunucusunun ayarları saklı kalır:
yeniden *Posta sunucusu (SMTP)* seçilince geri gelirler.

ser2netweb'in `login.microsoftonline.com`'a (HTTPS, 443; varsa `HTTPS_PROXY` ortam
değişkenindeki proxy üzerinden) ve `smtp.office365.com`'a (587 portu, doğrudan) ulaşabilmesi
gerekir.

## Çalışmıyorsa

Test mesajı Microsoft'un ne yanıt verdiğini söyler; özgün metin `all.log`'dadır.

| Mesaj | Ne yapmalı |
|---|---|
| istemci gizli anahtarının süresi dolmuş | uygulama kaydında yeni bir client secret oluşturup girin |
| istemci gizli anahtarı yanlış | client secret'ın *Secret ID*'sini değil *Value* değerini girin |
| bu istemci kimliğiyle bir uygulama yok, bu kiracı kimliğiyle bir kuruluş yok | iki kimliği uygulamanın *Overview* sayfasıyla karşılaştırın |
| posta sunucusu, uygulamanın bu posta kutusu adına göndermesine izin vermedi | yukarıdaki adımlardan biri eksiktir: `SMTP.SendAsApp` için yönetici onayı, service principal (*enterprise application*'ın object ID'siyle), posta kutusu izni, Authenticated SMTP; bir değişikliğin Microsoft'un tüm sunucularına ulaşması zaman alabilir |
| SMTP ile giriş kapalı | yukarıdaki `Set-CASMailbox` ya da kuruluşun security defaults ayarı |

**Client secret'ın süresi dolar.** Microsoft her client secret'a bir bitiş tarihi verir ve
ser2netweb bunu okuyamaz: takviminize bir hatırlatma koyun. O tarihten sonra e-posta gitmez; log
bunu yazar, e-postanın yanında ayarlanmış bir webhook ise her olayı almaya devam eder.

## Bilmekte yarar var

- Client secret, SMTP parolası gibi `config.json`'da saklanır, bir daha gösterilmez ve yalnızca
  `login.microsoftonline.com`'a gönderilir; token bellekte kalır (yaklaşık bir saat) ve yalnızca
  `smtp.office365.com`'a gider. İki bağlantıda da sunucunun sertifikası denetlenir.
- E-posta, *Gönderen* alanındaki posta kutusu adına gider; başka bir gönderen adresi
  desteklenmez.
- Yalnızca Microsoft 365'in dünya geneli hizmeti: Microsoft bu girişi ulusal bulutları (ABD
  devlet kurumları, Çin) için belgelemiyor.
- Henüz desteklenmiyor: Microsoft Graph üzerinden gönderme (security defaults açıkken de çalışır).
  Client secret yerine sertifika ve Google Workspace desteklenmez.
- 3.12 ya da öncesine dönerken: o sürümler bu ayarları tanımaz ve posta sunucusununkileri
  kullanır, bunlar boş olabilir: orada bir posta sunucusu ya da webhook girin.

Microsoft'un kendi sayfaları:
[OAuth ile SMTP](https://learn.microsoft.com/exchange/client-developer/legacy-protocols/how-to-authenticate-an-imap-pop-smtp-application-by-using-oauth),
[Authenticated SMTP](https://learn.microsoft.com/exchange/clients-and-mobile-in-exchange-online/authenticated-client-smtp-submission).

---

**Sonraki:** [Değişiklik geçmişi](change-history.md) · **İlgili:** [Bildirimler](features.md#bildirimler) · [Trafik içeriği uyarıları](content-alerts.md) · [Yapılandırma & durum dosyaları](configuration.md)
