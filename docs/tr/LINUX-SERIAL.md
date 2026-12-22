**🌐 [Türkçe](LINUX-SERIAL.md) · [English](../LINUX-SERIAL.md)**

# Linux'ta seri portlar: sorun giderme

Linux'ta bir seri portla ilgili sorunların çoğu ser2netweb'den kaynaklanmaz: hesabın cihaza
erişimi yoktur, portu başka bir program kullanıyordur ya da portun adı beklenenden farklıdır.
Her biri tek bir grup değişikliğiyle, tek bir udev kuralıyla ya da tek bir ayarla düzelir.
Panonun eşlemenin durumunun altında gösterdiğinden başlayın.

## Pano ne diyor

Eşlemenin durumu ve ipucu (ayrıca `GET /api/v1/status` içindeki `hint` ve `last_error` ile
eşlemenin log'u) neyin yanlış gittiğini söyler; `last_error` pyserial'ın kendi metnidir.

| Görünen | Neden | Çözüm |
|---|---|---|
| `[Errno 13] Permission denied` ve *… dialout grubuna (gid 20) ait ve ser2netweb kullanıcısı bu grupta değil* | ser2netweb'in çalıştığı hesap cihazın grubunda değil | [Gruplar](#gruplar) |
| *… kullanıcısı ser2netweb başladıktan sonra … grubuna eklendi* | grup ser2netweb çalışırken verildi | ser2netweb'i yeniden başlatın (`sudo systemctl restart ser2netweb`) |
| *… cihazını yalnızca root açabilir …* | cihaz root'un grubuna ait | ona seri port grubunu veren bir udev kuralı ([udev](#udev-kuralları)) |
| `[Errno 16] Device or resource busy` ya da *bu portu başka bir program diğer programlara kapatmış (TIOCEXCL)* | başka bir program portu dışlayıcı olarak açmış: ModemManager, klasik ser2net, brltty | [Portu kim tutuyor](#portu-kim-tutuyor) |
| `Could not exclusively lock port …`, *bu portu başka bir program kilitlemiş (flock)* | başka bir ser2netweb eşlemesi ya da kurulumu, picocom, tio, miniterm | o programı durdurun; portu bu ser2netweb'in kendi eşlemesi tutuyorsa *bu portu '…' eşlemesi açık tutuyor* onu belirtir |
| *… (PID …) bu portu kullanıyor: üzerinde bir UUCP kilit dosyası tutuyor* | minicom, cu (**Başka bir programın UUCP kilit dosyasıyla kilitlediği portu açma** açıkken) | o programı kapatın |
| durum `cihaz yok` (`device missing`), `[Errno 2] No such file or directory` | cihaz orada değil: çıkarılmış, henüz tanınmamış, yeniden takılınca başka bir ad almış | [Cihaz adları](#cihaz-adları) |
| *aynı zamanda çekirdek konsolu*, *bu portta bir oturum açma istemi çalışıyor* | çekirdek ya da bir getty portu kullanıyor | [Konsol ve oturum açma istemi](#konsol-ve-oturum-açma-istemi) |
| *ModemManager … portunu yoklayabilir* | ModemManager yeni bir `ttyACM*`'e AT komutları gönderiyor | [ModemManager](#modemmanager) |
| *açıkken N kez kapatıldı (hang-up) ve hemen yeniden açılabildi* | başka bir program (genellikle bir oturum açma istemi) portu kapatıyor (hang-up) | [Konsol ve oturum açma istemi](#konsol-ve-oturum-açma-istemi) |
| *RS-485 modu kapalı: port bunu kabul etmedi*, *RTS açık konuma alınamadı* | adaptörün ya da sürücünün RS-485 modu ya da modem hatları yok (çoğu USB adaptör) | otomatik yön denetimi olan bir adaptör kullanın ya da RS-485'in işaretini kaldırın |
| Raspberry Pi'nin parity'li GPIO UART'ında anlamsız karakterler, Modbus timeout'ları | mini UART'ta parity yok | [Raspberry Pi](#raspberry-pi) |

**Algılanan seri portlar** paneli portları, bir eşleme onları kullanmadan önce
**çekirdek konsolu**, **oturum açma istemi**, **ModemManager** ve **erişim yok** ile işaretler.

## Gruplar

Bir seri cihaz bir gruba aittir ve onu yalnızca grubun üyeleri (ve root) açabilir. Hangi grup
olduğunu cihaza sorun.

```bash
stat -L -c '%G (gid %g)' /dev/ttyUSB0      # Debian/Ubuntu'da dialout (gid 20), Fedora/RHEL'de dialout (18), Arch'ta uucp
sudo usermod -aG "$(stat -L -c %G /dev/ttyUSB0)" "$USER"     # ardından oturumu kapatıp yeniden açın
```

- **systemd** (`packaging/systemd/ser2netweb.service`, `ser2netweb@.service`, `ser2netweb-standalone.service`):
  unit hesaba grubu `SupplementaryGroups=dialout` ile verir. Seri grubunun adı başka olan bir
  dağıtımda (Arch, Manjaro, EndeavourOS: `uucp`) unit `status=216/GROUP` ile başarısız olur:
  grubu `sudo systemctl edit ser2netweb` ile ayarlayın:
  ```ini
  [Service]
  SupplementaryGroups=
  SupplementaryGroups=uucp
  ```
- **Docker:** entrypoint, olağan bir seri adla `--device` ile verilen her cihazın grubunu
  cihazın kendisinden alıp ser2netweb'e verir; bu yüzden `--group-add` gerekmez. Container'ın
  içinde başka bir ada eşlenen bir cihaz
  `--group-add "$(stat -L -c %g /dev/ttyUSB0)"` gerektirir (sayısal GID: `dialout` adı
  host'unkine değil, imajın 20'sine çözülür). Bkz. [`DOCKER.md`](DOCKER.md).
- Eksik bir grubu aşmak için ser2netweb'i asla root olarak çalıştırmayın.

## udev kuralları

`/etc/udev/rules.d/` içindeki bir kural, bir cihaz göründüğünde onun grubunu, modunu ya da
sabit bir adını ayarlar. Bir adaptörün özniteliklerini `udevadm info -a -n /dev/ttyUSB0` ile
bulun.

```text
# /etc/udev/rules.d/99-serial.rules
# root:root olarak gelen bir cihaz: ona seri port grubunu ver
SUBSYSTEM=="tty", KERNEL=="ttyAMA0", GROUP="dialout", MODE="0660"
# bir adaptör için sabit bir ad (seri numarasına göre)
SUBSYSTEM=="tty", ATTRS{idVendor}=="0403", ATTRS{idProduct}=="6001", ATTRS{serial}=="A1B2C3", SYMLINK+="plc1"
```

Ardından `sudo udevadm control --reload && sudo udevadm trigger`. Bir `SYMLINK` adı
(`/dev/plc1`) eşleme formunun **Cihaz** alanına yazılabilir (*Başka bir cihaz yolu…*).

## Cihaz adları

- `ttyUSB*` (FTDI, CH340, CP210x, PL2303) ve `ttyACM*` (USB CDC: Arduino, birçok modem)
  göründükleri sırayla numaralanır; bu yüzden yeniden takmadan ya da bir yeniden
  başlatmadan sonra iki adaptörün adları yer değiştirebilir. Şunlardan birini kullanın:
  - **`/dev/serial/by-id/…`** (Cihaz listesinde *Seri numarasına göre* altında): adaptör
    nereye takılırsa takılsın onu izler, ama kendi seri numarası olmayan iki özdeş adaptör
    aynı adı alır (*benzersiz değil* olarak işaretlenir);
  - **`/dev/serial/by-path/…`** (*USB soketine göre*): adaptör aynı sokette kaldıkça
    doğrudur;
  - **Adı değişirse bu cihazı USB kimliğiyle bul** (VID, PID ve seri numarası): ser2netweb
    numaralar değiştikten sonra adaptörü yeniden bulur ve onun adını alan başka bir adaptörü
    açmak yerine `cihaz yok` gösterir.
- Kart üzerindeki UART'lar `ttyS*` (PC), `ttyAMA*` (Raspberry Pi, diğer ARM kartlar),
  `ttymxc*` (i.MX), `ttyTHS*` (Jetson), `ttyPS*` (Zynq) adlarını alır: Cihaz listesi bir
  çekirdek seri sürücüsünün kaydettiği her portu gösterir, başka herhangi bir yol da
  yazılabilir.

## Portu kim tutuyor

```bash
sudo fuser -v /dev/ttyUSB0           # portu açık tutan süreçler
sudo lsof /dev/ttyUSB0
ls -l /run/lock/LCK..* /var/lock/LCK..* 2>/dev/null   # UUCP kilit dosyaları (minicom, cu)
cat /proc/locks                      # flock()'lar; inode `stat -L -c %i /dev/ttyUSB0` çıktısında
```

ser2netweb'in kendi kilitlemesinin yaptıkları (eşleme formu → *Seri hat* → *Diğer programları porttan uzak tutma*):
varsayılan olarak açık olan **Portu kilitle (flock)**, diğer ser2netweb eşlemelerini ve aynı
şekilde kilitleyen programları (picocom, tio, miniterm) dışarıda tutar; minicom'u, `cat`'i,
`stty`'yi, script'leri, bir oturum açma istemini ya da ModemManager'ı tutmaz. **Port açıkken
diğer programları dışarıda tut** (`TIOCEXCL`), root'unki dışında başka herhangi bir programın
portu açma girişimini meşgul hatasıyla başarısız kılar. **Başka bir programın UUCP kilit
dosyasıyla kilitlediği portu açma**, minicom'un ve cu'nun `LCK..` dosyalarına uyar
(ser2netweb hiç oluşturmaz). Bir container'ın içinde `--device` ile verilen bir port kendi
başına bir cihaz düğümüdür; bu yüzden oradaki bir kilit host'taki programları dışarıda
tutmayabilir.

## Konsol ve oturum açma istemi

Aynı zamanda çekirdek konsolu olan bir port çekirdeğin mesajlarını alır; bir oturum açma
istemi (`serial-getty@ttyS0.service`) de ondan okur ve her yeniden başladığında portu kapatır
(hang-up).

- Raspberry Pi: `sudo raspi-config` → *Interface Options* → *Serial Port*: login shell
  sorusuna *No*, seri donanım sorusuna *Yes*; yeniden başlatın.
- Diğer sistemlerde: `console=ttyS0,…`'ı çekirdek komut satırından kaldırın (GRUB:
  `/etc/default/grub` içindeki `GRUB_CMDLINE_LINUX`, ardından `sudo update-grub` ya da
  `sudo grub2-mkconfig -o /boot/grub2/grub.cfg`) ve oturum açma istemini durdurun:
  `sudo systemctl mask --now serial-getty@ttyS0.service`.

## ModemManager

ModemManager (masaüstü Ubuntu ve Fedora) modeme benzeyen yeni portları, özellikle USB CDC
`ttyACM*` cihazlarını AT komutlarıyla yoklar; sıradan USB seri adaptörlere (FTDI, CH340,
`ttyUSB*`) varsayılan olarak dokunmaz. Bir cihazı yok saymasını bir udev kuralıyla söyleyin:

```text
# /etc/udev/rules.d/99-ser2netweb-mm.rules (VID/PID: `udevadm info -a -n /dev/ttyACM0` çıktısından)
ATTRS{idVendor}=="2341", ENV{ID_MM_DEVICE_IGNORE}="1"
```

ardından `sudo udevadm control --reload && sudo udevadm trigger` çalıştırıp cihazı yeniden
takın. Modemi olmayan başsız bir gateway'de `sudo systemctl disable --now ModemManager` da iş
görür.

## brltty

Braille ekran daemon'u brltty (Ubuntu 22.04 dahil bazı masaüstü dağıtımlarda varsayılan
olarak kurulu gelir), bazı USB seri adaptörleri (CH340/CH341 dahil) braille ekranı sanıp
sahiplenir: `ttyUSB*` cihazı görünür ve hemen kaybolur. Braille ekranı kullanılmıyorsa:
`sudo apt remove brltty` ya da `sudo systemctl mask brltty-udev.service`, ardından adaptörü
yeniden takın. Bu olduğunda `journalctl -k` `usbfs: interface 0 claimed by ch341 while
'brltty' sets config` gösterir.

## Raspberry Pi

- GPIO başlığındaki UART (pin 8/10) `/dev/serial0`'dır; firmware'in oraya koyduğu UART'a bir
  bağlantıdır: Pi 3, 4 ya da Zero W'da **mini UART** `ttyS0` (tam PL011 UART `ttyAMA0`
  Bluetooth'u sürer); Pi 1, 2 ya da Zero'da `ttyAMA0`. Hangisi olduğunu `ls -l /dev/serial0`
  söyler. UART'lar yer değiştirdiğinde eşlemenin doğru kalması için Cihaz alanına
  `/dev/serial0` yazın.
- **Mini UART'ta parity yoktur** ve baud hızı çekirdek saatine (core clock) bağlıdır. Çift
  parity'li (8E1) Modbus RTU PL011 gerektirir: `config.txt`'ye (güncel Raspberry Pi OS'ta
  `/boot/firmware/config.txt`) `dtoverlay=disable-bt` (Bluetooth kapalı) ya da
  `dtoverlay=miniuart-bt` (Bluetooth mini UART'ta) ekleyin, yeniden başlatın;
  `/dev/serial0` o zaman `ttyAMA0`'ı gösterir.
- Pi 5'te GPIO başlığında bir PL011 ve ayrı bir debug UART konnektörü (`ttyAMA10`) vardır,
  Bluetooth takası yoktur; orada da `ls -l /dev/serial0`'a bakın.
- Önce seri konsolu kapatın ([yukarıda](#konsol-ve-oturum-açma-istemi)).
- Standalone `ser2netweb-linux-arm64` 64-bit bir işletim sistemi gerektirir; 32-bit Raspberry
  Pi OS'ta ser2netweb kaynaktan ya da Docker imajıyla (`linux/arm/v7`) çalışır.

## Hâlâ çözülmediyse

Panodaki eşleme durumu ve ipucu, eşlemenin log'unda hatanın çevresindeki satırlar,
`ser2netweb --about` ve `ls -l /dev/serial/by-id/ /dev/ttyUSB* /dev/ttyACM* 2>/dev/null` ile
`id ser2netweb` (servis kullanıcısı; 2.9.x'e kadar `ser2net`) çıktısıyla bir issue açın
(yayımlamak istemediğiniz seri numaralarını maskeleyin).
