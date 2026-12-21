---
title: "USB seri cihazı ağda paylaşma"
description: "Bir Windows ya da Linux bilgisayardaki USB-seri adaptörü ser2netweb ile diğer makinelere TCP portu olarak açın: kurulum, eşleme, izinli istemciler, denetim."
---

**🌐 [Türkçe](share-serial-port.md) · [English](../../use-cases/share-serial-port.md)**

# USB seri cihazı ağda paylaşma

Amaç: bir Windows ya da Linux bilgisayarın USB-seri adaptörüne bağlı cihaz, diğer
bilgisayarlardaki programların bağlandığı bir TCP portu olur.

## Gerekenler

- Adaptörün takılı olduğu bir bilgisayar: Windows 10/11 ya da Windows Server 2016 veya
  daha yenisi (x64), veya Linux — bu sayfa Debian, Ubuntu ya da 64-bit Raspberry Pi OS'u
  kullanır; diğer sistemler [Kurulum & Çalıştırma](../kilavuz/install.md) sayfasında.
- Cihazın seri ayarları: baud hızı, veri bitleri, parite, stop bitleri, akış denetimi.
- Linux: ser2netweb'in çalıştığı hesap seri cihazların grubunda olmalı (Debian, Ubuntu,
  Raspberry Pi OS, Fedora, RHEL ve openSUSE'de `dialout`; Arch, Manjaro ve EndeavourOS'ta
  `uucp`). Paketteki servis `ser2netweb` kullanıcısıyla, `dialout` grubuyla çalışır. Windows'ta COM portları
  için ek yetki gerekmez.

## Adımlar

1. **ser2netweb'i kurun ve servis olarak çalıştırın.**
   - Windows, yönetici olarak açılmış bir komut isteminden (konsol web arayüzünün adresini
     bir kez sorar):
     ```powershell
     winget install haliskilic.ser2netweb
     ser2netweb --install-service
     ```
     Servis kendi kopyasını `C:\Program Files\ser2netweb\` içinde çalıştırır; `winget upgrade`
     o kopyaya ulaşmaz: her yükseltmeden sonra `ser2netweb --install-service`'i yeniden
     çalıştırın (servisi yerinde yükseltir;
     [Windows](../../WINDOWS.md#winget-scoop-and-chocolatey), İngilizce).
   - Debian, Ubuntu, Raspberry Pi OS (64-bit), imzalı APT deposundan:
     ```bash
     sudo curl -fsSLo /usr/share/keyrings/ser2netweb-archive-keyring.gpg https://haliskilic.github.io/ser2netweb/ser2netweb-archive-keyring.gpg
     sudo curl -fsSLo /etc/apt/sources.list.d/ser2netweb.sources https://haliskilic.github.io/ser2netweb/ser2netweb.sources
     sudo apt update
     sudo apt install ser2netweb
     sudo systemctl enable --now ser2netweb
     ```
     Web arayüzü bundan sonra `127.0.0.1:8080`'de dinler. Başka bir bilgisayardan erişmek
     için `sudo systemctl edit ser2netweb` çalıştırıp aşağıdaki satırları ekleyin (ağ
     adresinde TLS kullanın) ve `sudo systemctl restart ser2netweb` yapın:
     ```ini
     [Service]
     Environment=SER2NETWEB_BIND_IP=0.0.0.0 SER2NETWEB_PORT=8080
     ```
2. **Web arayüzünü açın ve ilk ekranda yönetici parolasını belirleyin.** O makinede tarayıcı
   yoksa: `sudo -u ser2netweb ser2netweb --set-password admin` (Linux paketi).
3. **Eşlemeyi ekleyin:** panoda **Eşleme ekle**, tür **Seri ↔ Ağ**. **Cihaz** altında
   adaptörü seçin — Linux'ta tercihen yeniden takılınca da değişmeyen `/dev/serial/by-id/…`
   adını — ve seri ayarları girin. Ağ modu `server`, protokol `raw`, bir dinleme IP'si (IPv4
   için `0.0.0.0` ya da **Tüm arayüzler (IPv4 + IPv6)**) ve bir TCP portu, örneğin `4001`.
   **Adı değişirse bu cihazı USB kimliğiyle bul** (**Seri hat** bölümünde) işaretlenirse
   adaptör başka bir `ttyUSB` ya da COM numarasıyla gelse de doğru cihaz açılır.
4. **Kimin bağlanacağını sınırlayın:** formun **İstemciler ve erişim** bölümünde eşlemenin
   **İzin verilen istemci IP’leri** (IP ya da CIDR), **En fazla bağlantı** ve istemciler
   cihazı yalnızca izleyecekse **Salt okunur**. Şifreli bağlantı için eşlemeye **TLS**
   bölümünde bir TLS sertifikası ve anahtarı verin (eşleme başına TLS; bir istemci CA
   dosyasıyla yalnızca sertifikalı istemcileri kabul eder).
5. **Kalıcı yapın:** **Uygula ve varsayılan olarak kaydet**. Bir değişiklik varsayılan olarak
   kaydedilene kadar canlıdır; yeniden başlatma varsayılana döner.
6. **Yalnızca Windows — güvenlik duvarını açın** (servis güvenlik duvarının sorusunu hiç
   almaz):
   ```bat
   netsh advfirewall firewall add rule name="ser2netweb" dir=in action=allow program="C:\Program Files\ser2netweb\ser2netweb.exe" enable=yes
   ```
7. **Bağlanın:** diğer bilgisayardaki program, bilgisayarın adresine ve `4001` portuna bir
   TCP bağlantısı açar. Yalnızca COM portu ya da tty açabilen bir program istemci tarafında
   bir yönlendirici ister: bkz.
   [Sanal COM portları için RFC 2217 sunucusu](rfc2217-virtual-com.md).

## Çalıştığını denetleyin

- Panodaki eşleme satırı canlı durumunu gösterir; istemci gönderip cihaz yanıt verince
  **Gelen / Giden** sayaçları (cihazdan okunan ve cihaza yazılan baytlar) artar.
- Satırdaki **Konsol** cihazın gönderdiklerini gösterir (operatörler cihaza yazabilir); hex
  görünümü iki yönü de gösterir.
- **Geçmiş → Trafik geçmişi** istemcinin oturumunu adresiyle, başladığı zamanla ve taşıdığı
  veri miktarıyla listeler.
- Satırda `cihaz yok` ya da grubu adıyla anan bir ipucuyla "Permission denied" görünüyorsa
  sorun adaptörde ya da gruptadır: [Linux'ta seri portlar](../../LINUX-SERIAL.md)
  (İngilizce).

## Sınırlar

- **Raw TCP şifresizdir:** ağ yolundaki herkes okuyabilir ve gönderebilir. Eşlemeyi izin
  listesiyle güvenilir bir ağda tutun ya da eşlemenin TLS'ini kullanın (istemci de TLS
  konuşmalıdır).
- **`raw` yalnızca veri taşır:** seri ayarlar eşlemenindir, sunucuda sabittir ve raw TCP'de
  bant içi BREAK yoktur. Baud hızını, pariteyi ya da RTS/DTR'yi kendisi değiştiren bir
  istemci `rfc2217` protokolünü, telnet istemcisinin BREAK'i `telnet`'i ister.
- **Kendi seri numarası olmayan özdeş adaptörler** (CH340, çoğu PL2303) tek bir by-id adını
  ve tek bir USB kimliğini paylaşır: bunları USB soketine göre bağlayın
  (`/dev/serial/by-path`).
- **Porttaki başka programlar (Linux):** port kilidi aynı yolla kilitleyen programları
  dışarıda tutar; giriş ekranını, ModemManager'ı ya da kilit kullanmayan programları tutmaz
  (bkz. [Başka programlarla paylaşılan seri portlar](../kilavuz/usage.md#başka-programlarla-paylaşılan-seri-portlar-linux)).
- Snap yalnızca USB seri adaptörlere ulaşır.

## Başvuru

- [Kurulum & Çalıştırma](../kilavuz/install.md) ·
  [Windows paket yöneticileri](../kilavuz/install.md#windows-paket-yöneticileri-winget-scoop-chocolatey) ·
  [Paket depoları](../kilavuz/install.md#paket-depoları-apt-dnf-zypper) ·
  [Gereklilikler](../kilavuz/install.md#gereklilikler)
- [Kullanım](../kilavuz/usage.md) · [Özellikler: seri port ve ağ](../kilavuz/features.md#seri-port-ve-ağ) ·
  [Canlı ve varsayılan ayarlar](../kilavuz/live-settings.md)
- [Güvenlik](../kilavuz/security.md) · [Servis olarak çalıştırma](../kilavuz/service.md) ·
  [Trafik geçmişi](../kilavuz/traffic-history.md)
- İngilizce: [Windows](../../WINDOWS.md) ([Windows Firewall](../../WINDOWS.md#windows-firewall)) ·
  [Linux'ta seri portlar](../../LINUX-SERIAL.md) · [Sanal COM portları](../../VIRTUAL-COM.md)
