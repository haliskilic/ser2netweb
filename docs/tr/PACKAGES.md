**🌐 [Türkçe](PACKAGES.md) · [English](../PACKAGES.md)**

# Linux paket depoları (APT, DNF, zypper)

Projenin GitHub Pages'teki web sitesi, <https://haliskilic.github.io/ser2netweb/>, imzalı APT
ve DNF / zypper depoları sunar (talimatlar:
<https://haliskilic.github.io/ser2netweb/packages/>); bu depolarda ser2netweb'in en yeni üç
sürümünün (ön sürümler değil) x86_64 ve arm64 için `.deb` ve `.rpm` paketleri bulunur. Bunlar
sürüm dosyalarıdır, GitHub Releases'takilerin aynısı: her biri depoya girmeden önce sürümünün
`SHA256SUMS`'una ve derleme kaynağı imzasına (build provenance) karşı denetlenir, hiçbir şey
yeniden derlenmez; `.rpm` dosyalarına imzalama anahtarının imzası eklenir (aşağıda). Depo bir
kez eklenince paket yöneticisi güncellemeleri sistemin geri kalanıyla birlikte kurar. Paketin neleri kurduğu (binary, systemd unit'i,
`ser2netweb` hesabı ve `/var/lib/ser2netweb`) rehberin
[*Linux paketleri*](kilavuz/install.md#linux-paketleri-deb--rpm) bölümündedir.

- Debian 11+, Ubuntu 20.04+, 64-bit Raspberry Pi OS: amd64, arm64 (APT)
- Fedora, RHEL / AlmaLinux / Rocky Linux 8+: x86_64, aarch64 (DNF)
- openSUSE Leap 15.6 ve daha yenisi: x86_64, aarch64 (zypper)

Aşağıdaki komutlar `curl` gerektirir (Debian / Ubuntu: `sudo apt install curl ca-certificates`).

## Debian, Ubuntu, Raspberry Pi OS (APT)
```bash
sudo curl -fsSLo /usr/share/keyrings/ser2netweb-archive-keyring.gpg https://haliskilic.github.io/ser2netweb/ser2netweb-archive-keyring.gpg
sudo curl -fsSLo /etc/apt/sources.list.d/ser2netweb.sources https://haliskilic.github.io/ser2netweb/ser2netweb.sources
sudo apt update
sudo apt install ser2netweb
```
İlk komut [imzalama anahtarını](#imzalama-anahtarı)
`/usr/share/keyrings/ser2netweb-archive-keyring.gpg`'ye koyar, ikincisi `/etc/apt/sources.list.d/ser2netweb.sources` dosyasını ekler:
```
Types: deb
URIs: https://haliskilic.github.io/ser2netweb/deb
Suites: stable
Components: main
Architectures: amd64 arm64
Signed-By: /usr/share/keyrings/ser2netweb-archive-keyring.gpg
```
`Signed-By`, APT'nin bu deponun dizinlerini yalnızca bu anahtar imzalamışsa kabul etmesini
sağlar; bu anahtar da başka hiçbir depo için geçerli sayılmaz.

## Fedora, RHEL, AlmaLinux, Rocky (DNF)
```bash
sudo curl -fsSLo /etc/yum.repos.d/ser2netweb.repo https://haliskilic.github.io/ser2netweb/ser2netweb.repo
sudo dnf install ser2netweb
```
Bu, `/etc/yum.repos.d/ser2netweb.repo` dosyasını ekler (`baseurl=https://haliskilic.github.io/ser2netweb/rpm/$basearch`,
`repo_gpgcheck=1`, `gpgcheck=1`, `pkg_gpgcheck=1`; [aşağıya](#rpm-paketleri-nasıl-denetlenir) bakın).
İlk kurulumda dnf, `gpgkey=`'in belirttiği anahtarı indirir ve içe aktarmadan önce sorar
(`Importing GPG key 0x711BB799` … `Fingerprint: B587 60E7 C0B0 515E 81D2  50F9 8164 D694 711B B799`): yalnızca bu
parmak izini gösteriyorsa `y` yanıtı verin.

## openSUSE (zypper)
```bash
sudo rpm --import https://haliskilic.github.io/ser2netweb/ser2netweb-archive-keyring.asc
sudo zypper addrepo https://haliskilic.github.io/ser2netweb/ser2netweb.repo
sudo zypper refresh
sudo zypper install ser2netweb
```
`rpm --import` zypper'ın anahtara güvenmesini sağlar (`rpm -qa gpg-pubkey --qf '%{VERSION} %{SUMMARY}\n'`
güvenilen anahtarları listeler; bu anahtar "ser2netweb package signing"dir); `zypper addrepo`
dnf ile aynı `ser2netweb.repo` dosyasını okur.

## Sonra
Kurulum servisi başlatmaz: bunu `sudo systemctl enable --now ser2netweb` yapar, web arayüzü
de o zaman `127.0.0.1:8080`'de dinler; `sudo -u ser2netweb ser2netweb --set-password admin`
ilk parolayı belirler. Ağ adresi ve gerisi için rehberin
[*Servis olarak çalıştırma*](kilavuz/service.md) sayfasına bakın.

CAN hatları için paketler python-can ve cantools'u (binary'nin içinde), isteğe bağlı root
yardımcısı `ser2netweb-helper.service`'i (kurulur, etkinleştirilmez:
`/etc/ser2netweb/helper.json`'un adını verdiği CAN arayüzlerinin bit hızını ayarlar) ve
`/usr/share/doc/ser2netweb/examples` altında o dosyanın, systemd-networkd'nin CAN
ayarlarının ve yardımcının USB/IP drop-in'inin örneklerini getirir. Bir yükseltme çalışan
yardımcıyı servisle birlikte yeniden başlatır; paketi kaldırmak ikisini de durdurur ve devre
dışı bırakır. Kurulumu: [CAN.md](CAN.md#root-yardımcısı).
Binary ayrıca trafik geçmişinin SFTP ve SMB arşiv paketlerini de taşır (bcrypt ile asyncssh,
smbprotocol).

## İmzalama anahtarı
`InRelease` ve `Release.gpg` (APT), her `repodata/repomd.xml.asc` (DNF, zypper) ve depodaki
her `.rpm` dosyası şu anahtarla imzalıdır:

    B587 60E7 C0B0 515E 81D2  50F9 8164 D694 711B B799

(`B58760E7C0B0515E81D250F98164D694711BB799`), RSA 4096, "ser2netweb package signing
(https://github.com/haliskilic/ser2netweb)", 2031-11-12'ye kadar geçerli. Bu depoları imzalar,
başka hiçbir şeyi imzalamaz. Anahtar: <https://haliskilic.github.io/ser2netweb/ser2netweb-archive-keyring.asc>, APT'nin
`Signed-By`'ı için dearmor edilmiş hâli: <https://haliskilic.github.io/ser2netweb/ser2netweb-archive-keyring.gpg>; aynı dosya bu depoda
[`packaging/linux/ser2netweb-archive-keyring.asc`](../../packaging/linux/ser2netweb-archive-keyring.asc) olarak
bulunur. Elinizdekini denetlemek için:
```bash
gpg --show-keys /usr/share/keyrings/ser2netweb-archive-keyring.gpg
```
Süresi dolmadan önce anahtara daha ileri bir son kullanma tarihi verilir (aynı anahtar ve
parmak izi); APT kullanıcıları o zaman onu ilk kurulum komutuyla yeniden indirir, dnf ve
zypper kullanıcıları yeniden içe aktarır
(`sudo rpm --import https://haliskilic.github.io/ser2netweb/ser2netweb-archive-keyring.asc`).

## Güncelleme
```bash
sudo apt update
sudo apt install --only-upgrade ser2netweb
```
(ya da her şeyi birden: `sudo apt update && sudo apt upgrade`)
```bash
sudo dnf upgrade --refresh ser2netweb
```
```bash
sudo zypper refresh
sudo zypper update ser2netweb
```
Daha yeni bir paket çalışan servisi yeniden başlatır. Depo en yeni üç sürümü tutar; bu yüzden
aralarından daha eski biri de kurulabilir: `sudo apt install ser2netweb=X.Y.Z`
(geri dönmek için `--allow-downgrades`), `sudo dnf downgrade ser2netweb-X.Y.Z`,
`sudo zypper install --oldpackage ser2netweb-X.Y.Z`.

## Kaldırma
```bash
sudo apt remove ser2netweb
sudo rm /etc/apt/sources.list.d/ser2netweb.sources /usr/share/keyrings/ser2netweb-archive-keyring.gpg
```
```bash
sudo dnf remove ser2netweb
sudo rm /etc/yum.repos.d/ser2netweb.repo
```
```bash
sudo zypper remove ser2netweb
sudo zypper removerepo ser2netweb
```
Paketi kaldırmak servisi durdurur ve devre dışı bırakır; `/var/lib/ser2netweb`'i ve
`ser2netweb` hesabını bırakır (isterseniz elle silin). `rpm --import`'un (ya da dnf'in) RPM
veritabanına koyduğu bir anahtar orada kalır: `rpm -qa gpg-pubkey --qf '%{NAME}-%{VERSION}-%{RELEASE} %{SUMMARY}\n'`
onun adını verir, `sudo rpm -e <that name>` onu kaldırır.

## RPM paketleri nasıl denetlenir
Yukarıdaki anahtarla atılmış iki imza vardır ve dnf ile zypper, `ser2netweb.repo` onlara
söylediği için ikisini de denetler (`repo_gpgcheck=1` deponunkini; `gpgcheck=1` dnf için,
`pkg_gpgcheck=1` de zypper için paketlerinkini — zypper bu olmadan, depo imzası geçerliyse
paketlerin imzasına bakmaz; dnf 5 `pkg_gpgcheck`'i `gpgcheck`'in diğer adı olarak okur, dnf 4
onu atlar):
- deponunki: dnf ve zypper `repodata/repomd.xml`'i kullanmadan önce `repomd.xml.asc`'ye karşı
  doğrular; `repomd.xml` paket listesinin (`primary.xml.gz`) SHA-256'sını, o liste de her
  paketin SHA-256'sını ve boyutunu taşır, bunları indirdikleriyle karşılaştırırlar. Sunucuda
  ya da yolda değiştirilmiş bir paket ya da liste eşleşmez (iş akışı değiştirilmiş bir
  kopyanın reddedildiğini test eder);
- her paketin kendi imzası: `.rpm` dosyaları imza başlıklarında bir imza taşır (`rpmsign`,
  RSA/SHA-512); `rpm` bir paketi kurmadan önce onu denetler. Depodan indirilen bir kopya da,
  anahtar içe aktarılmışken
  (`sudo rpm --import https://haliskilic.github.io/ser2netweb/ser2netweb-archive-keyring.asc`),
  tek başına denetlenebilir:
  `rpm -K ser2netweb-X.Y.Z-1.x86_64.rpm` `digests signatures OK` der, kurulduktan sonra da
  `rpm -q --qf '%{RSAHEADER:pgpsig}\n' ser2netweb` anahtarı belirtir (`Key ID 8164d694711bb799`).
  `zypper repos` iki denetimi de *GPG Check* sütununda `(rp) Yes` olarak gösterir.

Paketler yayımlandıklarında değil, depo oluşturulurken imzalanır: imza sürümün dosyasına
eklenir, dosyanın başlığı, içeriği (payload) ve bunların özetleri olduğu gibi kalır (`rpm -K`
ikisi için de aynı `Header SHA256 digest` ve `Payload SHA256 digest`'i gösterir); böylece
depodaki her sürüm, eskiler dahil, imzalıdır. Her imza, paketinin derlenme zamanıyla (ya da
daha sonraysa anahtarın oluşturulma zamanıyla) atılır; bu yüzden bir sonraki deploy'da
yeniden imzalanan bir paket aynı dosyadır, anahtarla zaten geçerli bir imzası olan bir paket
de olduğu gibi bırakılır: bir dnf ya da zypper önbelleğinin depodan tuttukları dosyalarla
eşleşmeye devam eder. GitHub Releases'taki `.rpm`
dosyaları, `SHA256SUMS`'un ve derleme kaynağı imzasının ilgili olduğu imzasız derleme olarak
kalır (`gh attestation verify ser2netweb-X.Y.Z-1.x86_64.rpm -R haliskilic/ser2netweb`);
depodaki kopya onlardan yalnızca imza başlığıyla ayrılır, bu yüzden onu
`rpm -K` ile denetleyin. APT meta veri gibi çalışır: `InRelease` imzalıdır ve `Packages`'ın
SHA-256'sını taşır, `Packages` da her paketinkini (`.deb` dosyalarının kendi imzası
yoktur).

Paketler imzalanmaya başlamadan önce indirilmiş bir `ser2netweb.repo` `gpgcheck=0` der:
çalışmaya devam eder, imzalı meta veri de önceki gibi denetlenir. Her paketin de denetlenmesi
için dosyayı yeniden indirin (yukarıdaki kurulum komutu); zypper'da depoyu kaldırıp yeniden
ekleyin (`zypper removerepo ser2netweb`, sonra yukarıdaki komutlar), çünkü `addrepo` dosyayı
bir kez okur.

İmzalı paketlerle yapılan ilk deploy her `.rpm`'yi bir kez değiştirir (imza başlığını):
deponun meta verisini bundan önce önbelleğe almış bir dnf ya da zypper, meta veri yeniden
okunana kadar paketin indirdiğiyle eşleşmediğini söyler: `sudo dnf clean metadata` (ya da
`dnf … --refresh`), `sudo zypper refresh`.

## Depolar nasıl oluşturulur (bakımcılar için)
`.github/workflows/package-repo.yml`, `tools/release/package_repo.py`'yi çalıştırır:
1. **fetch**: yayımlanmış en yeni üç sürümün (sürüm numarasına göre; ön sürümler ve taslaklar
   asla) `.deb` / `.rpm` dosyaları; her biri sürümünün `SHA256SUMS`'una ve GitHub'ın
   listelediği digest'e karşı, ardından derleme kaynağı imzasına göre denetlenir
   (`gh attestation verify --signer-workflow …/release.yml`);
2. **build**: `pool/main/s/ser2netweb/` ve
   `dists/stable/main/binary-{amd64,arm64}/Packages(.gz)` (apt-ftparchive, yalnızca SHA-256,
   `by-hash/` altında da; böylece önbellekteki eski bir dizin daha yeni bir `InRelease` ile
   karışamaz) ve `dists/stable/Release` ile `deb/`; `repodata/` ile `rpm/x86_64/` ve
   `rpm/aarch64/` (createrepo_c, gzip, sqlite yok); `ser2netweb.sources`, `ser2netweb.repo`,
   `index.html`;
3. **sign**: her `.rpm` (`rpmsign --addsign`; ardından `rpm/<arch>/repodata/` imzalı
   dosyalar için yeniden oluşturulur), sonra `InRelease`, `Release.gpg`, `repomd.xml.asc`
   (SHA-512); deponun `PACKAGES_GPG_PRIVATE_KEY` / `PACKAGES_GPG_PASSPHRASE` secret'larındaki
   anahtarla (onları yalnızca bu adım alır; parmak izleri yukarıdaki parmak izi, yani commit
   edilmiş `packaging/linux/ser2netweb-archive-keyring.asc`'ninki ve
   `PACKAGES_GPG_FINGERPRINT`'inki olmalıdır), sonradan silinen geçici bir GnuPG home
   klasöründe (rpmsign'ın gpg'si parolayı oradaki bir dosyadan okur, asla argümanlarından
   değil); yayımlanan anahtarlık commit edilmiş dosyadır;
4. **verify**: her dizin listelediği dosyalara karşı, her imza `gpgv` ile, her `.rpm`
   `rpmkeys -K` ile denetlenir (yalnızca özetler değil, sitenin anahtarıyla geçerli bir imza);
5. **test**: `tests/package_repo_smoke.sh` ağacı 127.0.0.1'de sunar ve temiz Debian 12,
   Ubuntu 24.04, Fedora, AlmaLinux 9 ve openSUSE Leap 15.6 container'larında (x64; Debian ve
   Fedora arm64'te de) yukarıdaki komutları çalıştırır
   (`tools/release/package_repo.py commands`): `InRelease`'i ve `repomd.xml`'i imzalandıktan sonra değiştirilmiş bir kopya
   reddedilmelidir; sonra ser2netweb kurulur (dnf ve zypper `gpgcheck=1` ile),
   `ser2netweb --version` ve kurulu paketin sitenin anahtarıyla imzası denetlenir, paket
   güncellenir ve kaldırılır;
6. **deploy**: GitHub Pages'e (`main`'e ve `v*` etiketlerine izin veren `github-pages`
   ortamı), sonra aynı komutlar yayımlanan siteye karşı.

İş akışı, release.yml bir sürüm yayımladığında (onun *start the release channels* işi iş
akışını `main` üzerinde başlatır: GitHub, kendi token'ının oluşturduğu bir sürüm için hiçbir
iş akışı başlatmaz), elle yayımlanan bir sürüm için ve *Actions → Package repositories → Run
workflow*'dan çalışır; oradaki `tag` depoları o sürümdeki hâliyle oluşturur (o sürüm ve
ondan önceki iki sürüm; bir geri alma); yalnızca web sitesi için de belgeleri ya da siteyi
değiştiren `main`'e bir push'ta çalışır (aşağıda).
İş akışını, bir geri alma ya da yeniden deploy için de, **`main`'den** (varsayılan) **`tag`
ile** çalıştırın, asla eski bir etiketin ya da dalın iş akışı kopyasından değil: o kopya eski
`tools/release/package_repo.py`'yi çalıştırır; paketler imzalanmadan önceki bir kopya da
imzasız `.rpm` dosyaları deploy eder, `gpgcheck=1` olan bir sistem de onları reddeder.
İş akışını, `packaging/`'i, aracı ya da smoke test'i değiştiren bir pull request, işin içinde
üretilen tek kullanımlık bir anahtarla imzalanmış bir ağacı derleyip test eder (`.rpm`
dosyalarını da; o anahtara karşı `rpmkeys -K` ile denetlenir ve `gpgcheck=1` ile kurulur) ve
hiçbir şey deploy etmez; `main` dışında bir dalda elle başlatılan bir çalıştırma ve
`PACKAGES_GPG_PRIVATE_KEY` olmayan bir çalıştırma da (bir notla) öyle: imzalama anahtarının
secret'larını yalnızca bir sürümün çalıştırması ve `main`'de ya da bir `v*` etiketinde elle
başlatılan bir çalıştırma alır ve onunla imzalar. Web sitesini (`website/`, `mkdocs.yml`,
`requirements/docs.txt`, `tools/build/build_site.py`) değiştiren bir pull request de iş
akışını aynı şekilde çalıştırır.

Her çalıştırma, projenin web sitesi dahil sitenin tamamını yayımlar: giriş sayfası
(`website/`) ve `/docs/`'taki belgeler (`mkdocs.yml`, `docs/`'taki rehberler) depolardaki en
yeni sürüm için ayrı bir işte, imzalama anahtarı olmadan derlenir (`tools/build/build_site.py`,
`requirements/docs.txt`'ten MkDocs) ve dosyaları yollarını ve baytlarını koruyan depo
ağacının çevresine birleştirilir (`build_site.py merge` bir depo yolundaki bir sayfayı
reddeder ve sonrasında her depo dosyasının SHA-256'sını denetler). Container testleri ve
GitHub Pages bu birleştirilmiş ağacı alır. Web sitesinin derlemesi başarısız olursa (MkDocs,
kırık bir bağlantı, PyPI) hiçbir şey deploy edilmez; bu yüzden bir sürümün paketleri de
depolara ulaşmaz: siteyi `main`'de düzeltin, sonra iş akışını `main`'den sürümün `tag`'iyle
çalıştırın.

**Yalnızca web sitesi çalıştırmaları.** `docs/`, `website/`, `mkdocs.yml`,
`requirements/docs.txt` ya da `tools/build/build_site.py`'yi değiştiren `main`'e bir push ve
*website_only* ile elle başlatılan bir çalıştırma, web sitesini GitHub Pages'in o anda sunduğu
depoların çevresinde yayımlar: hiçbir şey yeniden derlenmez ya da imzalanmaz ve imzalama
anahtarı kullanılmaz. `tools/release/package_repo.py mirror`, depoların meta verisinin adını
verdiği her dosyayı (`InRelease`, `Release`, `Release.gpg`, dizinler ve by-hash kopyaları,
pool; her mimarinin `repomd.xml`'i, onun `.asc`'si, listelediği dosyalar ve paketler),
`.sources` / `.repo` dosyalarını ve bayt bayt commit edilmiş dosya olması gereken anahtarlığı
indirir; her mimarinin dizini (APT amd64 ve arm64, DNF x86_64 ve aarch64), tek bir deploy'un
dizinleri gibi, aynı sürümleri içermelidir (bunlardan birini önceki deploy'dan sunan bir
önbellek reddedilir); sonra `verify`, bir derlemede olduğu gibi her imzayı ve her dosyayı
dizinine karşı denetler. Eksik ya da değişmiş bir dosya, bozuk bir imza ya da deploy'ların
karışması durumunda hiçbir şey deploy edilmez (birkaç dakika yeniden dener, çünkü GitHub
Pages'in önbelleği bir süre iki deploy'un dosyalarını sunabilir). Böylece bir geri alma
sonraki belge değişikliklerinde de yayında kalır, dnf, zypper ve apt'nin önbelleğe aldığı
depo meta verisi de eşleşmeye devam eder.

Tam çalıştırmalar (bir sürümünki, `tag` ile elle başlatılan) ve yalnızca web sitesi
çalıştırmaları kendi concurrency gruplarında bekler (`package-repo`, `package-repo-website`);
böylece bir belge push'u, başka birini bekleyen bir sürüm çalıştırmasının yerini hiçbir
zaman almaz (GitHub grup başına bir bekleyen çalıştırma tutar). Deploy işleri sırayla
çalışır (`package-repo-pages`) ve yalnızca web sitesi çalıştırması deploy etmeden önce
GitHub'ın `github-pages` deploy'larına bakar: depoları indirildikten sonra biri başarılı
olduysa (ya da yerine başkası geçtiyse), bu arada bir sürümün ya da bir geri almanın
çalıştırması deploy etmiştir ve bu ağaç depoları eski hâline getirirdi; bu yüzden hiçbir şey
deploy etmez ve başarısız olur (*GitHub Pages was deployed again …*). İş akışını yalnızca
başarısız işini değil, bütün olarak yeniden çalıştırın (*website_only* ya da yeniden push):
yeniden çalıştırılan bir iş eski indirme zamanını korur. Tam bir çalıştırma, başladığı
commit'in web sitesini yayımlar. Yalnızca web sitesi çalıştırması, yayımlanandan daha yeni
bir sürüm çıkmışsa da uyarır (*… v3.x.y is out: unless that is a rollback …*); o zaman iş
akışını `main`'den o `tag` ile çalıştırın.

Web sitesinden eski bir etiket (3.6.0 ve öncesi) için elle yayımlanan bir sürüm, iş akışının
o etiketteki kopyasını çalıştırır; o kopya depoları tek başına, kökte eski talimat sayfasıyla
ve web sitesi olmadan deploy eder: ardından iş akışını `main`'den o `tag` ile çalıştırın.

Her sürüm yaklaşık 95 MB ekler (dört paket); üç sürüm GitHub Pages'in 1 GB'lık site sınırının
rahatça içinde kalır (araçtaki `KEEP`; web sitesi yaklaşık 13 MB ekler). Yerelde, `PATH`'te
apt-ftparchive, createrepo_c ve rpm (rpmsign, rpmkeys) varken:
`python3 tools/release/package_repo.py fetch dl`, `build dl site`, `sign site --test-key`,
`verify site --any-key` ya da yayımlanan ağaç için `mirror site`; smoke test Docker
gerektirir.

Burada (henüz) olmayanlar: dağıtımların kendi depoları (Debian, Ubuntu, Fedora: sponsorlarla
ve kaynaktan derlemelerle uzun bir inceleme süreci) ve Flatpak (bir masaüstü sandbox'ı,
sistem servisi için değil).
