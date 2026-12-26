**🌐 [Türkçe](PACKAGING.md) · [English](../../maintainers/PACKAGING.md)**

# ser2netweb'i bir dağıtım için paketlemek

Paketleyiciler için: ser2netweb'in bir Linux ya da BSD dağıtımından ne beklediği, hangi
sürümlerle çalıştığı ve neden, her dağıtımda neyin hâlâ eksik olduğu. Kullanıcılar
ser2netweb'i sürüm dosyalarıyla, imajla ya da pip ile kurar ([README](../../../README.tr.md), [rehber](../kilavuz/install.md)).

ser2netweb saf Python bir uygulamadır: setuptools ile `pyproject.toml`'dan derlenen (PEP 517,
`python -m build` ya da dağıtımın pyproject makroları) `ser2netweb` paketi (şablonlar,
statik dosyalar ve çeviriler içindedir) ve `ser2netweb` komutu (`ser2netweb.cli:main`,
`python -m ser2netweb` de). Python 3.10 ya da daha yenisi gerekir.
Onun bir paketi verisini, dağıtımın servis unit'inin `--data-dir` ile gösterdiği yerde tutar
(bir `pip` kurulumunun varsayılanı kullanıcının veri klasörüdür, `ser2netweb/layout.py`;
aşağıdaki `ser2netweb/distro.json`'u yazan bir paketinki ise servisinin veri dizini).
Sürümün git etiketinden alınan tarball'da testler vardır; PyPI'daki sdist'te yoktur.

## ser2netweb'e bir dağıtımın paketi olduğunu bildirmek

Sistemin `site-packages`'ına `.dist-info`'suyla kurulan bir dağıtım paketi ser2netweb'e bir
pip kurulumu gibi görünür: `--data-dir` olmadan verisini kullanıcının veri klasöründe
tutardı, `--about` `Build: Python package (pip / pipx)` derdi ve eksik bir isteğe bağlı
paketin ipucu `pip install "ser2netweb[mqtt]"`'i önerirdi. Bu yüzden `packaging/` içindeki
her tarif derlemeden önce kaynak ağacına `ser2netweb/distro.json`'u yazar
(`pyproject.toml`'un paket verisi onu wheel'e alır; böylece dağıtımın kendi araçları onu
geri kalanıyla birlikte paketler, check adımının testleri de onu görür):

```json
{"distribution": "Debian", "data_dir": "/var/lib/ser2netweb", "optional": "sudo apt install python3-{dist}"}
```

- `distribution` (zorunlu): `--about`'un gösterdiği ad, `Build: distribution package (Debian)`;
- `data_dir`: paketin servisinin veri dizini; `--data-dir` verilmediğinde varsayılan budur
  (`sudo -u ser2netweb ser2netweb --set-password admin` böylece servisin verisi üzerinde
  çalışır); bu dizinde `config.json` yokken kullanıcının veri klasöründe varsa (dosyadan önce
  bir tariften derlenen paket pip kurulumu sanılıyordu, elle çalıştırılan bir kopya da
  verisini orada tutmuştu), Homebrew formülünde olduğu gibi varsayılan o klasör olarak kalır;
  verilmezse pip'teki gibi kullanıcının veri klasörü (nixpkgs: paketi NixOS dışında da
  çalışır);
- `optional`: dağıtımın isteğe bağlı bir paketi nasıl kurduğu, eksik bir paketin ipucu
  için: `{dist}` (PyPI adı: `paho-mqtt`, `ldap3`, `authlib`, `cryptography`, `asyncssh`,
  `smbprotocol`) ya da `{extra}` (`mqtt`, `ldap`, `oidc`, `tls`, `sftp`, `smb`) içeren bir
  komut ya da her PyPI adı için bir komut veren bir nesne; nesnede olmayan bir ad, dağıtımın
  onun paketini sunmadığı anlamına gelir. CAN hatlarının `python-can`'i ve `cantools`'u
  buradaki hiçbir tarifte yoktur (bir SocketCAN adaptörü ikisini de gerektirmez): nesne
  onlardan biri için bir komut vermedikçe ipuçları paketin onları getirmediğini söyler.

Dosya olmadan (başka bir tarifin paketi ya da okunamayan bir dosya) ser2netweb pip'in
düzenini korur. `.dist-info`'nun `INSTALLER`'ı yerine paketin içinde bir işaret dosyası
seçildi: her derleme aracı onu yazmaz (Arch, Alpine, FreeBSD ve MacPorts'un kullandığı
`python -m installer` yazmaz; Fedora `rpm`, conda `conda` yazar) ve hiçbiri hangi dağıtım
olduğunu, paketin servisinin verisini nerede tuttuğunu ya da dağıtımın bir paketi nasıl
adlandırdığını söylemez.

## Bağımlılıklar ve alt sınırları

`pyproject.toml` her bağımlılığa bir **alt sınır** verir: ser2netweb'in birlikte çalıştığı
en eski sürüm; mümkün olan yerde aşağıdaki dağıtımlardan birinin sunduğu en eski sürüm
seçildi. Üst sınır yoktur: ancak ser2netweb'i bozduğu bilinen bir sürüm için konur, öyle bir
sürüm de yok.

| Paket | Alt sınır | Neye göre | ser2netweb ne için kullanır |
|---|---|---|---|
| Python | 3.10 | ser2netweb'in desteklediği en eski Python | |
| pyserial | 3.5 | her dağıtım 3.5'i sunar (2020) | seri portlar (`ser2netweb/engine/serial_compat.py` bazı kısımlarını kendi koduyla değiştirir) |
| pyserial-asyncio-fast | 0.16, bir paket için isteğe bağlı | serial_compat'ın düzeltmelerinin ve yerleşik kopyanın hedeflediği sürüm | bir seri portun asyncio transport'u; o yoksa ser2netweb'in aynı kodun kopyası (aşağıda) |
| starlette | 0.46.1 | Debian 13 | web arayüzü ve REST API; 1.6'da gelenlerin yerine geçen kod var (aşağıda) |
| uvicorn | 0.32.0 | Debian 13 | HTTP sunucusu; `ser2netweb/web/httpguard.py` onun h11 protokolünden alt sınıf türetir |
| h11 | 0.14.0 | Debian 13, Ubuntu 26.04, RHEL/EPEL 10 | uvicorn'un HTTP/1.1 ayrıştırıcısı; httpguard da kullanır |
| websockets | 14.2 | RHEL 10 | uvicorn'un WebSocket gerçeklemesi (konsol, hex görünümü) |
| python-multipart | 0.0.20 | Debian 13, Ubuntu 26.04 | Starlette'in form ayrıştırıcısı |
| jinja2 | 3.1.6 | buradaki her dağıtımın sunduğu sürüm | sayfa şablonları |
| markupsafe | 2.1.3 | RHEL 10 | şablonlarda ve sayfalarda kaçış (escaping) |
| psutil | 5.9.8 | RHEL 10 | ağ arayüzü listeleri (o yoksa standart kütüphane kullanılır) |
| exceptiongroup | 1.2.0 | yalnızca Python 3.10 | istisna gruplarının backport'u |
| taskgroup | 0.2.2 | yalnızca Python 3.10 | `asyncio.TaskGroup` / `asyncio.Runner` backport'ları |

Ekler (`ser2netweb[mqtt]`, `[ldap]`, `[oidc]`, `[tls]`, `[can]`, `[dbc]`, `[sftp]`,
`[smb]`, `[all]`): her özellik, paketi olmadan neyin eksik kaldığını arayüzde ve log'da
söyler. Buradaki tarifler `can` ve `dbc`'yi dışarıda bırakır: CAN hatlarının SocketCAN
adaptörleri iki paketi de gerektirmez (python-can Linux sürücüsü olmayan adaptörler için,
cantools ARXML, KCD ve SYM veritabanları içindir: DBC dosyaları onsuz okunur), dağıtımlardaki
adları ve sürümleri de çok farklıdır. Tarifler `mqtt`, `ldap`, `oidc`, `tls`, `sftp`
(`asyncssh` ve `bcrypt`) ve `smb`'yi (`smbprotocol`) dağıtımın paketlediği her yerde sunar,
eksik olanları da `ser2netweb/distro.json`'un `optional` nesnesinden çıkarır; böylece arayüz
kullanıcılara dağıtımda onların paketi olmadığını söyler (`smbprotocol` Debian, Ubuntu,
Alpine, Void, Gentoo ve MacPorts'ta yok; `asyncssh` Void'de yok). Homebrew formülü
(`packaging/homebrew/make_formula.py`) saf Python `asyncssh`'i (parolalarla, şifresiz
OpenSSH anahtarlarıyla ve PEM/PKCS#8 anahtarlarıyla SFTP) ve `smbprotocol` + `pyspnego`'yu
(SMB) içerir; `bcrypt`'i (parolalı OpenSSH anahtarları) dışarıda bırakır, çünkü `bcrypt`'in
Rust uzantısını PyPI'daki sdist'ten vendored crate'ler olmadan derlemek Rust'ı da getirir ve
her kaynaktan kurulumda derleme sırasında ağ erişimi gerektirir. Standalone binary'lerde,
Docker imajında, `.deb`/`.rpm`'de, snap'te, AUR `-bin`'de, Scoop'ta, winget'te,
Chocolatey'de ve `pipx install "ser2netweb[all]"`'da `bcrypt` dahil hepsi vardır.

| Ek | Paket | Alt sınır | Neye göre |
|---|---|---|---|
| mqtt | paho-mqtt | 1.6.1 | Ubuntu 24.04, Arch, Alpine (1.x ve 2.x ikisi de çalışır) |
| ldap | ldap3 | 2.9.1 | son sürümü; her dağıtım onu sunar |
| oidc | authlib | 1.4.0 | Fedora 43; 1.3, `kid`'i olmayan bir ID token'ı sağlayıcının anahtar setine karşı reddeder |
| tls | cryptography | 43.0.0 | Debian 13 |
| can | python-can | 4.6.1 | 4.6.0 klasik bir bit hızındaki SLCAN adaptörünü reddeder (bir veri bit hızı da ister) |
| dbc | cantools | 40.0.0 | 40 serisinin ilk sürümü |
| sftp | asyncssh (`bcrypt` ekiyle) | 2.20.0 | Debian 13 (Ubuntu 26.04: 2.21.1; Fedora 44, EPEL 10: 2.24.0); bcrypt, parolalı OpenSSH anahtarları için: Debian 13'ün 4.2.0'ı |
| smb | smbprotocol | 1.9.0 | EPEL 10 (Fedora 44 ve 45: 1.15.0; Debian'da ve Ubuntu'da yok); pyspnego'su: Debian 13'ün 0.10.2'si |

Alt sınırların doğru kalması şöyle sağlanır:

- **CI'ın "minimum dependencies" işi** (`.github/workflows/ci.yml`) Python 3.10'da yalnızca
  [`requirements/min.pins`](../../../requirements/min.pins)'i kurar — her alt sınırı tam
  olarak, bir de onların kendi bağımlılıklarının buradaki bir dağıtımın sunduğu en eski
  sürümünü (Python 3.10'da anyio 4.8.0, click 8.1.7, idna 3.7, typing_extensions 4.12.2) — ve
  bütün test takımını bunun üzerinde çalıştırır: web arayüzü, REST API, küme,
  eklerinin alt sınırlarıyla MQTT, LDAP ve OIDC, socat üzerinden seri veri yolları. Çoğu
  dağıtımın yapacağı gibi pyserial-asyncio-fast olmadan çalışır. Bu iş bir merge koşulu
  değildir: tutmayan bir alt sınır önce orada görünür. Sonra alt sınır yükseltilir
  (`pyproject.toml`, `requirements/min.pins` ve bu sayfa birlikte) ya da koda bir yedek yol
  eklenir.
- `tests/packaging/test_pyproject.py`, `requirements.txt`'in her sabitlemesinin alt
  sınırında ya da üstünde ve varsa üst sınırın içinde olduğunu, `requirements/min.pins`'te de
  tam olarak `pyproject.toml`'un alt sınırlarının bulunduğunu denetler.
- Üst sınır olmadığı için daha yeni bir sürüm de geçerlidir. `.github/workflows/latest-deps.yml`
  test takımını her hafta her bağımlılığın ve ekin en yeni sürümüyle (en yeni Python'da)
  çalıştırır; böylece ser2netweb'i bozan bir upstream sürümü bir hafta içinde görünür.
  `tests/packaging/test_dependency_internals.py`, ser2netweb'in dayandığı bağımlılıkların
  belgelenmemiş kısımlarını (`ser2netweb/web/httpguard.py`'nin alt sınıfını türettiği
  uvicorn'un h11 protokolü; pyserial'ın ve pyserial-asyncio-fast'in sınıfları; Starlette'in
  StaticFiles ve Route kancaları) hangi sürüm kuruluysa ona karşı denetler ve neyin yer
  değiştirdiğini söyler. Bir dağıtımın kendi test çalıştırması (`python3 tests/run_all.py`)
  onu da çalıştırır.
- Alt sınırlar neyin çalıştığıyla ilgilidir, güvenlikle değil. Bazı alt sınır sürümlerinin
  sonradan düzeltilmiş, yayımlanmış açıkları vardır (örneğin 0.16.0'dan önceki h11:
  CVE-2025-43859); bir dağıtımın kendi derlemesi kendi güvenlik düzeltmelerini taşır
  (örneğin Debian 13'ün `starlette 0.46.1-3+deb13u3`'ünde CVE-2025-62727 ve 2026'nın dört
  CVE'si için backport'lar var), pip de en yeni sürümleri kurar. CI'ın pip-audit'i
  sabitlemeleri denetler.

## Binary'ler, imaj ve wheel test edilen seti korur

Alt sınırlar bir dağıtımın neye karşı derleyebileceğini genişletir; sürüm dosyalarının
neyle çalıştığını değiştirmez:

- **standalone binary'ler**, onlardan yapılan **.deb / .rpm paketleri** ve **Docker
  imajı** hash kilitli `requirements/lock.txt`'i (Python 3.12) kurar: alt sınırlar ne olursa
  olsun önceki sabitlemelerin aynısı;
- bir **kaynak kurulumu** (checkout) ilk açılışında `requirements.txt`'in sabitlemelerini
  `vendor/wheels`'ten `./lib`'e kurar (`bootstrap.py`), pyserial-asyncio-fast dahil;
- **PyPI wheel'inin** meta verisinde aralıklar vardır ve pip her birinin en yeni sürümünü
  kurar: bugünün sabitlemeleri (Dependabot onları güncel tutar, test matrisi onlarla
  çalışır, CI'ın "pypi package" işi de wheel'i bağımlılıklarıyla birlikte PyPI'dan kurar);
- sabitlenmiş setle aşağıdaki uyumluluk kodu devreye girmez: Starlette'in kendi gövde
  sınırları ve pyserial-asyncio-fast'in kendi transport'u kullanılır (testler ikisini de
  denetler).

## Eski sürümler için uyumluluk kodu

- **1.6'dan önceki Starlette** (Debian 13'ün 0.46'sı, Ubuntu 26.04'ün 0.50'si, Fedora
  43/44'ün 0.52'si, Alpine'in 1.1'i): `ser2netweb/web/starlette_compat.py`
  `RequestBodyLimitMiddleware`'i (Starlette 1.10'unkinin lisansıyla birlikte bir kopyası) ve
  `max_body_size`'lı bir `Route` getirir; böylece her istek gövdesi sınırını korur (üstünde
  413). `tests/web/test_starlette_compat.py` aynı isteklere kopyalarla ve Starlette'in
  kendileriyle yanıt verdirip sonuçları karşılaştırır. Starlette 1.4'ten önce urlencoded
  gönderilen bir form (tarayıcının giriş formunu gönderdiği gibi) formun alan sayısı ve alan
  boyutu sınırlarına tabi değildir; gövde sınırı yine geçerlidir (giriş formları için 64 KiB).
- **pyserial-asyncio-fast yoksa** (çoğu dağıtım): `ser2netweb/engine/serial_transport.py`,
  pyserial-asyncio-fast 0.16'nın `SerialTransport`'unun BSD lisansıyla birlikte değiştirilmeden
  kopyalanmış hâlidir; `serial_asyncio_fast` import edilemediğinde `serial_compat` onun
  üzerine kurulur. Açılış log'u bunu bir kez söyler, `--about` da pyserial-asyncio-fast'i "not
  installed (its transport is built in)" olarak listeler. `tests/serial/test_serial_compat.py`
  kopyayı metninin bir hash'ine ve kurulu bir 0.16'ya karşı denetler, pyserial-asyncio-fast
  gizlenmiş olarak bir kez daha çalışır. Bu yüzden bir paket bu bağımlılığı dışarıda
  bırakabilir (derlemede satırı `pyproject.toml`'un `dependencies`'inden silin ya da
  dağıtımın çalışma zamanı bağımlılıklarını nasıl türettiğine göre onu listelemeyin).
  Birkaç dağıtımın sunduğu eski **pyserial-asyncio** 0.6 bunun yerine geçmez ve
  kullanılmaz: bir porta farklı yazar ve onu farklı kapatır (olay döngüsünde bloklayan
  flush'lar).
- **0.51'den önceki uvicorn** WebSocket'leri websockets'in eski (legacy) gerçeklemesiyle
  sunar (daha yeni sürümler onun sans-I/O olanını seçer); ikisi de çalışır. websockets 14 ya
  da daha yenisiyle bu, uvicorn'un kodunda DeprecationWarning'lere yol açar; Python bunları
  varsayılan olarak göstermez.

## Dağıtımlardaki sürümler

Sürümler 2026-11-13'te (`asyncssh` / `bcrypt` / `smbprotocol` 2026-12-15'te) dağıtımların paket dizinlerinden alındı (Debian'ın madison'u ve
sources.debian.org, Launchpad, Fedora'nın mdapi'si, RHEL için CentOS Stream'in depoları,
openSUSE'nin indirme sunucusu, archlinux.org, nixpkgs'in `nixos-unstable` dalı,
pkgs.alpinelinux.org, FreeBSD ports ağacı, conda-forge için anaconda.org). Sürüm,
dağıtımın revizyonu olmadan upstream'inkidir. **yok**: paketlenmemiş; ✗: alt sınırın
altında; †: EPEL taşımadığı için RHEL'in kendi depolarından (CentOS Stream);
¹ ser2netweb'in kendi bağımlılığı değil, `requirements/min.pins`'in test ettiği sürüm;
² yalnızca Python 3.10'da gerekir. Python sütunu dağıtımın varsayılan `python3`'üdür.
**sabitlenmiş** satırı 3.12.0'daki `requirements/lock.txt`'tir; güncel sürümler dosyadadır.

| | Python | pyserial | pyserial-asyncio-fast | starlette | uvicorn | h11 | websockets | python-multipart | jinja2 | markupsafe | psutil |
|---|---|---|---|---|---|---|---|---|---|---|---|
| **alt sınır** (pyproject.toml) | 3.10 | 3.5 | 0.16 (isteğe bağlı) | 0.46.1 | 0.32.0 | 0.14.0 | 14.2 | 0.0.20 | 3.1.6 | 2.1.3 | 5.9.8 |
| **sabitlenmiş** (Python 3.12) | 3.12 | 3.5 | 0.16 | 1.10.0 | 0.54.0 | 0.16.0 | 17.4 | 0.0.33 | 3.1.6 | 3.0.4 | 7.2.2 |
| Debian 13 trixie (stable) | 3.13 | 3.5 | **yok** | 0.46.1 | 0.32.0 | 0.14.0 | 15.0.1 | 0.0.20 | 3.1.6 | 2.1.5 | 7.0.0 |
| Debian testing (forky) | 3.14 | 3.5 | **yok** | 1.9.0 | 0.53.0 | 0.16.0 | 17.1 | 0.0.33 | 3.1.6 | 3.0.3 | 7.2.2 |
| Ubuntu 24.04 LTS | 3.12 | 3.5 | **yok** | 0.31.1 ✗ | 0.27.1 ✗ | 0.14.0 | 10.4 ✗ | 0.0.9 ✗ | 3.1.2 ✗ | 2.1.5 | 5.9.8 |
| Ubuntu 26.04 LTS | 3.14 | 3.5 | **yok** | 0.50.0 | 0.38.0 | 0.14.0 | 15.0.1 | 0.0.20 | 3.1.6 | 3.0.3 | 7.1.0 |
| Ubuntu 26.10 | 3.14 | 3.5 | **yok** | 1.7.0 | 0.38.0 | 0.16.0 | 16.0 | 0.0.32 | 3.1.6 | 3.0.3 | 7.1.0 |
| Fedora 43 | 3.14 | 3.5 | **yok** | 0.52.1 | 0.35.0 | 0.16.0 | 15.0.1 | 0.0.33 | 3.1.6 | 3.0.2 | 7.0.0 |
| Fedora 44 | 3.14 | 3.5 | **yok** | 0.52.1 | 0.40.0 | 0.16.0 | 15.0.1 | 0.0.33 | 3.1.6 | 3.0.2 | 7.2.2 |
| Fedora 45 | 3.15 | 3.5 | **yok** | 1.7.0 | 0.40.0 | 0.16.0 | 15.0.1 | 0.0.33 | 3.1.6 | 3.0.2 | 7.2.2 |
| Fedora rawhide | 3.15 | 3.5 | **yok** | 1.10.0 | 0.40.0 | 0.16.0 | 15.0.1 | 0.0.33 | 3.1.6 | 3.0.4 | 7.2.2 |
| EPEL 9 (RHEL 9) | 3.9† | 3.4† ✗ | **yok** | **yok** | **yok** | 0.13.0 ✗ | 14.2† | 0.0.20 | 2.11.3† ✗ | 1.1.1† ✗ | 5.8.0† ✗ |
| EPEL 10 (RHEL 10) | 3.12† | 3.5† | **yok** | 0.47.0 | 0.35.0 | 0.14.0 | 14.2† | 0.0.33 | 3.1.6† | 2.1.3† | 5.9.8† |
| openSUSE Tumbleweed | 3.13 | 3.5 | **yok** | 1.10.0 | 0.51.0 | 0.16.0 | 16.0 | 0.0.32 | 3.1.6 | 3.0.3 | 7.2.2 |
| Arch Linux | 3.14 | 3.5 | **yok** | 1.10.0 | 0.54.0 | 0.16.0 | 17.2 | 0.0.33 | 3.1.6 | 3.0.4 | 7.2.2 |
| nixpkgs unstable | 3.14 | 3.5 | 0.16 | 1.7.0 | 0.51.0 | 0.16.0 | 17.0.1 | 0.0.32 | 3.1.6 | 3.0.4 | 7.2.2 |
| Alpine edge | 3.14 | 3.5 | **yok** | 1.1.0 | 0.44.0 | 0.16.0 | 17.3 | 0.0.32 | 3.1.6 | 3.0.3 | 7.2.2 |
| FreeBSD ports | 3.12 | 3.5 | 0.16 | 1.10.0 | 0.54.0 | 0.16.0 | 17.4 | 0.0.33 | 3.1.6 | 3.0.4 | 7.2.2 |
| conda-forge | 3.10+ | 3.5 | **yok** | 1.10.0 | 0.54.0 | 0.16.0 | 17.4 | 0.0.33 | 3.1.6 | 3.0.4 | 7.2.2 |

| | anyio | click | idna | typing_extensions | exceptiongroup | taskgroup | paho-mqtt | ldap3 | authlib | cryptography | asyncssh | bcrypt | smbprotocol |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| **alt sınır** (pyproject.toml) | 4.8.0 ¹ | 8.1.7 ¹ | 3.7 ¹ | 4.9.0 ¹ | 1.2.0 (3.10) | 0.2.2 (3.10) | 1.6.1 | 2.9.1 | 1.4.0 | 43.0.0 | 2.20.0 | 4.2.0 ¹ | 1.9.0 |
| **sabitlenmiş** (Python 3.12) | 4.16.0 | 8.5.1 | 3.22 | 4.16.0 | 1.3.2 (3.10) | 0.2.2 (3.10) | 2.2.0 | 2.9.1 | 1.9.12 | 51.0.1 | 2.25.0 | 5.1.0 | 1.17.0 |
| Debian 13 trixie (stable) | 4.8.0 | 8.1.8 | 3.10 | 4.13.2 | 1.2.2 | gerekmez ² | 2.1.0 | 2.9.1 | 1.6.0 | 43.0.0 | 2.20.0 | 4.2.0 | **yok** |
| Debian testing (forky) | 4.15.1 | 8.3.3 | 3.20 | 4.16.0 | gerekmez ² | gerekmez ² | 2.1.0 | 2.9.1 | 1.9.1 | 49.0.0 | 2.24.0 | 5.0.0 | **yok** |
| Ubuntu 24.04 LTS | 4.2.0 ✗ | 8.1.6 ✗ | 3.6 ✗ | 4.10.0 | 1.2.0 | gerekmez ² | 1.6.1 | 2.9.1 | 1.3.0 ✗ | 41.0.7 ✗ | **yok** | 3.2.2 ✗ | **yok** |
| Ubuntu 26.04 LTS | 4.11.0 | 8.1.8 | 3.11 | 4.15.0 | gerekmez ² | gerekmez ² | 2.1.0 | 2.9.1 | 1.6.7 | 46.0.5 | 2.21.1 | 5.0.0 | **yok** |
| Ubuntu 26.10 | 4.15.1 | 8.3.3 | 3.18 | 4.16.0 | gerekmez ² | gerekmez ² | 2.1.0 | 2.9.1 | 1.7.2 | 49.0.0 | 2.23.0 | 5.0.0 | **yok** |
| Fedora 43 | 4.13.0 | 8.1.7 | 3.18 | 4.16.0 | 1.3.0 | gerekmez ² | 2.1.0 | 2.9.1 | 1.4.0 | 46.0.7 | 2.23.1 | 4.3.0 | 1.15.0 |
| Fedora 44 | 4.13.0 | 8.3.1 | 3.18 | 4.16.0 | 1.3.0 | gerekmez ² | 2.1.0 | 2.9.1 | 1.9.5 | 50.0.0 | 2.24.0 | 4.3.0 | 1.15.0 |
| Fedora 45 | 4.15.1 | 8.4.2 | 3.18 | 4.16.0 | 1.3.0 | gerekmez ² | 2.1.0 | 2.9.1 | 1.9.5 | 50.0.0 | 2.24.2 | 4.3.0 | 1.15.0 |
| Fedora rawhide | 4.15.1 | 8.4.2 | 3.20 | 4.16.0 | 1.3.0 | gerekmez ² | 2.2.0 | 2.9.1 | 1.9.5 | 50.0.0 | 2.24.2 | 4.3.0 | 1.15.0 |
| EPEL 9 (RHEL 9) | 3.5.0 ✗ | 8.0.3 ✗ | 2.10† ✗ | 4.16.0 | gerekmez ² | gerekmez ² | 1.6.1 | 2.8.1 ✗ | 1.0.1 ✗ | 36.0.1† ✗ | **yok** | **yok** | **yok** |
| EPEL 10 (RHEL 10) | 4.8.0 | 8.1.7 | 3.7† | 4.9.0† | gerekmez ² | gerekmez ² | 2.1.0 | 2.9.1 | 1.3.2 ✗ | 49.0.0† | 2.24.0 | 4.3.0 | 1.9.0 |
| openSUSE Tumbleweed | 4.15.1 | 8.5.1 | 3.20 | 4.16.0 | 1.3.1 | gerekmez ² | 2.1.0 | 2.9.1 | 1.9.1 | 50.0.1 | 2.24.2 | 5.0.0 | 1.17.0 |
| Arch Linux | 4.16.0 | 8.5.1 | 3.20 | 4.16.0 | 1.3.1 | gerekmez ² | 1.6.1 | 2.9.1 | 1.9.3 | 50.0.2 | 2.24.2 | 5.1.0 | 1.17.0 |
| nixpkgs unstable | 4.15.1 | 8.4.2 | 3.20 | 4.16.0 | 1.3.1 | gerekmez ² | 2.1.0 | 2.9.1 | 1.9.1 | 50.0.2 | 2.24.1 | 5.0.0 | 1.17.0 |
| Alpine edge | 4.16.0 | 8.4.2 | 3.20 | 4.16.0 | gerekmez ² | gerekmez ² | 1.6.1 | 2.9.1 | 1.6.11 | 50.0.0 | 2.24.1 | 5.1.0 | **yok** |
| FreeBSD ports | 4.16.0 | 8.5.0 | 3.20 | 4.16.0 | 1.3.1 | 0.2.2 | 2.1.0 | 2.9.1 | 1.9.5 | 50.0.2 | 2.24.2 | 5.1.0 | 1.17.0 |
| conda-forge | 4.16.0 | 8.5.1 | 3.19 | 4.16.0 | 1.3.1 | 0.2.2 | 2.2.0 | 2.9.1 | 1.9.5 | 50.0.2 | 2.24.1 | 5.1.0 | 1.17.0 |

## Her dağıtımda eksik olanlar

Yukarıdaki alt sınırlara göre (bir paketin tarifleri için: `packaging/`):

- **Debian 13 (stable), Debian testing, Ubuntu 26.04 LTS, Ubuntu 26.10:** yalnızca
  pyserial-asyncio-fast (bir paket onu dışarıda bırakabilir) ve isteğe bağlı `smbprotocol`
  (Debian'da ve Ubuntu'da yok). Geri kalan her şey arşivde var (Debian'ın binary paketleri:
  `python3-serial`, `python3-starlette`, `python3-uvicorn`, `python3-h11`,
  `python3-websockets`, `python3-python-multipart` (`python3-multipart` değil, o başka bir
  kütüphane), `python3-jinja2`, `python3-markupsafe`, `python3-psutil`; ekler
  `python3-paho-mqtt`, `python3-ldap3`, `python3-authlib`, `python3-cryptography`,
  `python3-asyncssh`, `python3-bcrypt`).
- **Ubuntu 24.04 LTS:** üzerinde derlemek için fazla eski: Starlette 0.31, uvicorn 0.27,
  websockets 10.4, python-multipart 0.0.9 ve Jinja 3.1.2 alt sınırların altında (authlib
  1.3 ve cryptography 41 de eklerinkilerin altında). Ubuntu 24.04 makineleri sürümün
  `.deb`'ini, standalone binary'yi, imajı ya da bir pipx kurulumunu çalıştırır.
- **Fedora 43, 44, 45, rawhide:** yalnızca pyserial-asyncio-fast (dışarıda bırakın). Adlar:
  `python3-pyserial`, `python3-starlette`, `python3-uvicorn`, `python3-websockets`,
  `python3-python-multipart`, ….
- **EPEL 10 (RHEL 10 ve onu yeniden derleyen dağıtımlar):** pyserial-asyncio-fast (dışarıda
  bırakın); authlib 1.3.2 `oidc` ekinin alt sınırının altında, bu yüzden orada OpenID Connect
  ile giriş daha yeni bir `python3-authlib` gerektirir. Starlette, uvicorn, h11,
  python-multipart, anyio ve click EPEL 10'dan, geri kalanı RHEL 10'un kendi depolarından
  gelir.
- **EPEL 9 (RHEL 9):** hedef değil: `python3`'ü 3.9, Starlette ve uvicorn da
  paketlenmemiş. RHEL 9 makineleri sürümün `.rpm`'ini, standalone binary'yi ya da imajı
  çalıştırır.
- **openSUSE Tumbleweed:** yalnızca pyserial-asyncio-fast (dışarıda bırakın); geri kalan her
  şey `python313-` / `python314-` flavour'larında var.
- **Arch Linux:** yalnızca pyserial-asyncio-fast (dışarıda bırakın). uvicorn'un paketinin
  adı `uvicorn`, Jinja'nınki `python-jinja`.
- **nixpkgs:** hiçbir şey: `pyserial-asyncio-fast` da `python3Packages`'ta var.
- **Alpine edge:** pyserial-asyncio-fast (dışarıda bırakın) ve isteğe bağlı `smbprotocol`
  (paketlenmemiş). uvicorn'un paketinin adı `uvicorn` (community), geri kalanlarınki `py3-…`
  (ekler: `py3-paho-mqtt`, `py3-ldap3`, `py3-authlib`, `py3-cryptography`, `py3-asyncssh`,
  `py3-bcrypt`).
- **FreeBSD ports:** hiçbir şey: `comms/py-pyserial-asyncio-fast` da orada (ports'un
  varsayılan Python'u 3.12).
- **conda-forge:** yalnızca pyserial-asyncio-fast (dışarıda bırakın; oradaki
  `pyserial-asyncio` eski 0.6'dır, ser2netweb onu kullanmaz).

Buradaki hiçbir dağıtım Python 3.10 çalıştırmıyor, bu yüzden hiçbiri exceptiongroup ya da
taskgroup gerektirmez.

## Bir pakette CAN hatları

Bir paketin CAN hatları için ([CAN.md](../CAN.md)), yukarıdaki iki isteğe bağlı kütüphane
dışında gerektirdikleri:

- **Servis unit'i CAN soketlerine izin verir:** `RestrictAddressFamilies=`'de `AF_CAN`;
  `packaging/systemd/`'deki ve `packaging/`'deki her unit'te olduğu gibi
  (`tests/packaging/test_systemd_units.py` ve `tests/packaging/test_distro_recipes.py`
  onları denetler). Unit hiçbir çekirdek modülü yüklemez (`ProtectKernelModules=`); bir
  adaptörün sürücüsü adaptör takıldığında yüklenir.
- **Root yardımcısı isteğe bağlıdır.** `ser2netweb helper` (ya da `python3 -E -s -m
  ser2netweb.helper`), `/etc/ser2netweb/helper.json`'un adını verdiği CAN arayüzlerinin bit
  hızını ayarlayan küçük bir root servisidir; o olmadan ser2netweb bir arayüzün ayarlarını
  yalnızca okur. Sürümün `.deb` / `.rpm`'i onu
  `/usr/lib/systemd/system/ser2netweb-helper.service` olarak, etkinleştirmeden kurar
  (`tools/build/build_packages.py helper-unit`); buradaki tarifler onu henüz içermiyor. Onu
  içerecek bir tarif `packaging/systemd/ser2netweb-helper.service`'i (ya da `-standalone`
  olanı) `ExecStart=`'ı paketin programını gösterecek şekilde alsın, sandbox'ını korusun
  (root olarak yalnızca `CAP_NET_ADMIN` ile çalışır ve root'a ve `ser2netweb` hesabına yanıt
  verir), onu asla etkinleştirmesin ve yükseltmede yeniden başlatsın. Bir USB adaptörünü
  USB/IP üzerinden ödünç vermek `packaging/can/helper-usbip.conf` drop-in'ini de gerektirir.
- **Örnekler**, belge olarak kurulmaya değer: `packaging/can/helper.json` (yardımcının izin
  listesi), `packaging/can/80-can.network` (systemd-networkd'nin CAN ayarları),
  `packaging/can/helper-usbip.conf`.
- **İstemci** `clients/ser2netweb-can`, MIT lisanslı ayrı bir Python paketidir (kendi
  `pyproject.toml`'u ve sürümü vardır): ser2netweb'in sdist'inin ya da wheel'inin parçası
  değildir ve bir dağıtım onu ayrıca paketleyebilir (`packaging/debian/debian/copyright`
  onun dosyalarını zaten adlandırır).

## Dağıtımlar için tarifler

`packaging/` bu dağıtımların her biri için bir kaynak paket tarifi tutar. Her biri sürüm
etiketinin tarball'ını (`https://github.com/haliskilic/ser2netweb/archive/refs/tags/vX.Y.Z.tar.gz`,
testleri içerir) yalnızca dağıtımın kendi paketleriyle derler, pyserial-asyncio-fast'i
dışarıda bırakır (yerleşik transport); `/usr/bin/ser2netweb`'i, `.deb` / `.rpm`'in
sıkılaştırılmış unit'ini (etkinleştirilmemiş), `ser2netweb` hesabını (sysusers.d),
`/var/lib/ser2netweb`'i (tmpfiles.d, 0700) ve belgeleri kurar; check adımında da sunucu
başlatmayan ve ağ soketi açmayan testleri çalıştırır. Belgeler, dağıtımın onları tuttuğu
yere `.deb` / `.rpm`'deki gibi kurulur (Gentoo ebuild'i de aynı biçimde kurar): README'ler ve
`docs/`'un `README.md`'si (klasörün GitHub'daki dizini) dışındaki her sayfası, İngilizce ve
Türkçe, bağlantılar internetsiz de çalışsın diye `docs/`'taki düzenle: `GUIDE.md` ve konu
rehberleri (`CAN.md`, `DOCKER.md`, ...), `user-guide/`, `use-cases/`, `maintainers/` ve `tr/`
(`REHBER.md`, Türkçe konu rehberleri, `kilavuz/`, `use-cases/`, `maintainers/`); ekran
görüntüleri olmadan. Hiçbir tarif klasik C ser2net'in paketinin adını vermez: ikisi yan yana
kurulur.

| Dağıtım | Tarif | CI'da derlendiği imaj | Linter |
|---|---|---|---|
| Debian, Ubuntu | `packaging/debian/debian/` (kaynak ve binary paket `ser2netweb`) | `debian:unstable`, `debian:trixie`, `ubuntu:26.04` | lintian; autopkgtest `debian/tests`'i çalıştırır |
| Fedora, EPEL | `packaging/fedora/ser2netweb.spec` | `fedora:rawhide`, `fedora:latest`; EPEL ve CRB ile `almalinux:10` | rpmlint |
| openSUSE | `packaging/opensuse/ser2netweb.spec`, `ser2netweb.changes` | `opensuse/tumbleweed` | rpmlint |
| Arch Linux | `packaging/arch/ser2netweb/PKGBUILD`, `.SRCINFO` | `archlinux:latest` | namcap |
| Alpine | `packaging/alpine/ser2netweb/APKBUILD`, bir OpenRC servisiyle | `alpine:edge` | apkbuild-lint |

**Birini yerelde derlemek** (docker; makineye hiçbir şey kurulmaz). Deponun
kökünden:

```sh
sh tests/distro_build.sh prepare          # build/distro/: bu commit'in ağacı, etiketin tarball'ı olarak
                                          # (ya da: prepare v3.0.1, o etiketin GitHub'daki tarball'ı)
docker run --rm -v "$PWD:/src" -w /src debian:unstable     sh tests/distro_build.sh debian
docker run --rm -v "$PWD:/src" -w /src fedora:rawhide      sh tests/distro_build.sh fedora
docker run --rm -v "$PWD:/src" -w /src almalinux:10        sh tests/distro_build.sh epel
docker run --rm -v "$PWD:/src" -w /src opensuse/tumbleweed sh tests/distro_build.sh opensuse
docker run --rm -v "$PWD:/src" -w /src archlinux:latest    sh tests/distro_build.sh arch
docker run --rm -v "$PWD:/src" -w /src alpine:edge         sh tests/distro_build.sh alpine
```

Her biri ayrıcalıksız bir kullanıcı olarak derler, linter'dan geçirir (linter'ın bir hatası
derlemeyi başarısız kılar), paketi dağıtımın paket yöneticisiyle kurar ve
`tests/distro_smoke.py`'yi çalıştırır: `--version`, `--about`, unit ya da OpenRC betiği,
hesap, `ser2net` adlı bir paketle hiçbir ilişki olmaması, sonra hesap olarak
`--set-password`, 127.0.0.1'de `/healthz`'ye ve `--healthcheck`'e yanıt veren bir başlatma
ve bir durdurma. Paketler ve linter'ın raporu `build/distro/<target>/`'a düşer.
`.github/workflows/distro-packages.yml` aynısını bir tarifi değiştiren bir pull request
için, elle (isteğe bağlı olarak bir sürüm etiketi için) ve her pazartesi çalıştırır;
böylece bir dağıtımın ser2netweb'i bozan daha yeni bağımlılıkları ortaya çıkar; merge
koşulu değildir.

**Bir sürümden sonra:** `python3 tools/release/bump_recipes.py X.Y.Z` her tarifin sürümünü
ayarlar, changelog kayıtlarını ekler (Debian, Fedora, openSUSE), etiketin tarball'ının
sağlama toplamlarını (Arch'ın sha256'sı, Alpine'in sha512'si) ve Arch'ın `.SRCINFO`'sunu
yazar; sonucu commit edin.
`tests/packaging/test_distro_recipes.py` tarifleri `pyproject.toml`'a (bağımlılıklar ve
alt sınırlar), `ser2netweb/__init__.py`'ye (sürüm) ve `.deb` / `.rpm`'in unit'ine karşı
denetler; böylece değişen bir bağımlılık ya da unit, tarifler ona uyana kadar orada
başarısız olur. **Gönderilecek ilk sürüm 3.0.1'dir:** 3.0.0'ın etiketinde hâlâ eski, dar
bağımlılık aralıkları vardı ve yerleşik transport yoktu; bu yüzden hiçbir dağıtım onu kendi
paketleriyle derleyemez.

Check adımları `tests/packaging/test_dependency_internals.py`'yi ve
`tests/serial/test_serial_compat.py`'yi de çalıştırır; bunlar ser2netweb'in dayandığı
bağımlılık kodunu denetler. Bir dağıtımın derlemesinde (ağaçta tarifin
`ser2netweb/distro.json`'u varken) yalnızca dağıtım paketlerinin yaptığı şeylerde başarısız
olmak yerine bunları söylerler: sabitlenmiş sürümünkinden farklı pyserial kodu (Fedora'nın
pyserial 3.5'i upstream'in özel baud hızları için sonraki düzeltmelerini taşır, bu yüzden
glibc 2.42'nin reddini taklit eden test düzeneğinin orada reddedecek bir şeyi yoktur) ve bir
paketin dışarıda bıraktığı, yalnızca Windows'a ait pyserial modülleri (openSUSE'ninkinde
`serialwin32` yok). Geri kalan her şey, yerleşik transport'un hash'i ve denetledikleri her
davranış, ser2netweb'in kendi CI'ındaki kadar katıdır; orada değişen bir sabitleme yine
başarısız olur.

### Debian ve Ubuntu

- **Düzen:** `dh-sequence-python3`, `pybuild-plugin-pyproject` ve
  `dh-sequence-installsysusers` ile `debhelper-compat (= 13)`; `Rules-Requires-Root: no`;
  `3.0 (quilt)`; binary paket `ser2netweb` (`Architecture: all`, comm bölümü).
- **Tarball yeniden paketlenir**, `vendor/wheels` olmadan (önceden derlenmiş wheel'ler,
  bazıları derlenmiş kod içerir): `debian/copyright`'ta `Files-Excluded`, sürüm
  `X.Y.Z+ds-1`; `debian/watch` GitHub'ın etiket API'sini okur (`uscan`).
- `ser2netweb/web/static/` içindeki **tarayıcı kütüphaneleri** (htmx, xterm.js, onun fit
  eklentisi) küçültülmüştür (minified). Kaynakları `debian/missing-sources/`'a gider;
  onları `vendor/npm/package.json`'un kaydettiği npm sürümlerinden
  `python3 packaging/debian/missing_sources.py <source tree>` üretir (yaklaşık 1 MB, bu
  depoda tutulmaz; CI her derleme için üretir). Debian'ın `libjs-htmx`'i unstable'da htmx
  4'tür (ser2netweb htmx 2 için yazılmıştır) ve Starlette'in statik dosya işleyicisi paketin
  dışına çıkan sembolik bağlantıları izlemez; bu yüzden gömülü kopyalar kalır.
- **Servis:** `dh_installsystemd --no-enable`: kurulur, ne etkinleştirilir ne başlatılır;
  çalışıyorsa bir yükseltme onu yeniden başlatır. Nasıl açılacağını `README.Debian` söyler.
- **Ubuntu** paketi Debian'dan alır. 26.04 onu olduğu gibi derler; 24.04 fazla eski
  (yukarıda).
- **Göndermek için:** (1) ITP hata kaydını (wnpp paketi) açın ve numarasını `debian/changelog`'a
  yazın (`Closes: #NNNNNNN`; o zamana kadar lintian `initial-upload-closes-no-bugs` uyarısı
  verir); (2) bir salsa.debian.org hesabı, paketleme bir git-buildpackage deposunda (ideal
  olarak Debian Python Team altında: `Maintainer: Debian Python Team
  <team+python@tracker.debian.org>`, `Uploaders:` bakımcı ve `Vcs-Git` /
  `Vcs-Browser` ile); (3) mentors.debian.net'e yükleyin ve bir sponsor isteyin
  (`sponsorship-requests`'e karşı bir RFS hata kaydı ya da Python Team'in IRC kanalı / listesi).

### Fedora ve EPEL

- `%pyproject_buildrequires` / `%pyproject_wheel` / `%pyproject_install` /
  `%pyproject_save_files -l`; `%prep` pyserial-asyncio-fast satırını `pyproject.toml`'dan
  siler, böylece üretilen Requires diğer dokuz bağımlılık ve alt sınırlarıdır. Ekler
  `Recommends`'tır. `%check`: `%pyproject_check_import` ve testler.
- Paketle gelen kod bildirilir: `Provides: bundled(js-htmx)`, `bundled(js-xterm)`,
  `bundled(js-xterm-addon-fit)`, `bundled(python3dist(pyserial-asyncio-fast))`; tarayıcı
  kütüphanelerinin npm sürümleri `Source4`–`Source6`'dır, böylece SRPM onların kaynaklarını
  taşır.
- **EPEL 10:** RHEL 10'un `python3-setuptools`'u 69'dur, `pyproject.toml`'un lisans
  alanlarından eskidir (PEP 639'un `license = "AGPL-3.0-only"`'si ve `license-files`,
  setuptools 77). RHEL 10'da ve daha eskisinde (`%bcond old_setuptools`) `%prep` onları
  derlemenin kopyasından çıkarır, FreeBSD'nin port'unun yaptığı gibi (`license = {text = …}`,
  `license-files` yok, sürümsüz `setuptools`); `%install` de lisans metinlerini
  `.dist-info`'nun `licenses/`'ına, setuptools 77'nin koyacağı ve web arayüzünün
  `/licenses` sayfasının okuduğu yere koyar. PyPI dosyaları PEP 639 meta verisini korur;
  `tests/packaging/test_distro_recipes.py` yamanın başka hiçbir şeyi değiştirmediğini
  denetler. AlmaLinux 10 ayağı da diğerleri gibi geçmek zorundadır.
  Oradaki `python3-authlib` 1.3.2, OIDC ekinin 1.4.0'ının altındadır; yalnızca bir `Recommends`.
- **Göndermek için:** bir Fedora hesabı (FAS), yerelde `fedora-review -b <bug>`, Red Hat
  Bugzilla'da (ürün Fedora, bileşen Package Review) spec'e ve SRPM'e (bir Copr derlemesi
  ya da fedorapeople alanı) bağlantılar veren bir inceleme isteği ve ilk paket için
  `packager` grubuna girmek üzere bir sponsor. EPEL dalları Fedora paketi var olduktan sonra istenir.

### openSUSE

- Dağıtımın varsayılan Python'u için bir uygulama paketi (`%define pythons python3`),
  `%pyproject_wheel` / `%pyproject_install`, `sysuser-tools` üzerinden hesap
  (`%sysusers_generate_pre`), `%service_add_*` / `%service_del_*` üzerinden servis
  (openSUSE'nin preset'leri onu kapalı bırakır).
- **Göndermek için:** bir openSUSE hesabı; bir home projesinde (`home:<user>`)
  `osc mkpac ser2netweb`, spec'i, `ser2netweb.changes`'ı, unit'i, sysusers ve tmpfiles
  dosyalarını ve tarball'ı ekleyin (`osc service runall download_files` ya da elle indirme),
  `openSUSE_Tumbleweed` için derleyin, sonra uygun bir devel projesine
  (`devel:languages:python` ya da `hardware`) `osc submitrequest`, oradan da `openSUSE:Factory`'ye.

### Arch Linux

- Bir kaynak PKGBUILD'i (`python-build`, `python-installer`, `python-wheel`,
  `python-setuptools`), resmî depolardan bağımlılıklar, `optdepends` olarak ekler. Unit,
  Arch'ın seri port grubu olan `uucp` grubunda çalışır.
- O ve AUR'daki `ser2netweb-bin` (`packaging/aur/`, standalone binary) aynı dosyaları
  kurar: bunda `conflicts=('ser2netweb-bin')`, onda `provides=('ser2netweb')` ve
  `conflicts=('ser2netweb')` var.
- **Göndermek için:** ikinci bir AUR paketi olarak, `ser2netweb`: `git clone
  ssh://aur@aur.archlinux.org/ser2netweb.git`, `packaging/arch/ser2netweb/`'in dosyalarını
  (`.SRCINFO` ile) içine kopyalayın, AUR hesabının SSH anahtarıyla commit edip push edin.
  Resmî depolar için onu sahiplenen bir Package Maintainer gerekir.

### Alpine

- `py3-gpep517` / `py3-installer`, `-pyc`, `-doc`, `-openrc` alt paketleri. Alpine'de
  systemd yok: unit'in yerini `ser2netweb.initd` (supervise-daemon, `ser2netweb` olarak, veri
  dizini başlangıçta 0700 yapılır, `reload` SIGHUP gönderir) ve `ser2netweb.confd` (veri
  dizini, bind adresi ve port, açık dosyalar) tutar; `ser2netweb.pre-install` de hesabı
  oluşturur ve `dialout`'a ekler. Alpine'de isteğe bağlı bağımlılık yok: onları gerektiren
  özellikler için `py3-paho-mqtt`, `py3-ldap3`, `py3-authlib`, `py3-cryptography` ya da
  `py3-asyncssh` + `py3-bcrypt` kurun (`smbprotocol` Alpine'de paketlenmemiş).
- **Göndermek için:** gitlab.alpinelinux.org'da bir hesap, `alpine/aports`'u fork edin, dört
  dosyayla `testing/ser2netweb/`'i ekleyin, `testing/ser2netweb: new aport` olarak commit
  edin, bir merge request açın; onun CI'ı her mimari için derler.

## Tarifler: nixpkgs, Void Linux, Gentoo (GURU), FreeBSD ports, MacPorts

Bu depodaki beş tarif ser2netweb'i bu dağıtımların her birinin yaptığı gibi derler ve oraya
gönderilmeye hazırdır: `packaging/nix`, `packaging/void`, `packaging/gentoo`,
`packaging/freebsd` ve `packaging/macports`. Her biri sürümün git etiketinin tarball'ını
(`https://github.com/haliskilic/ser2netweb/archive/refs/tags/vX.Y.Z.tar.gz`, testleri
içerir; PyPI sdist'i içermez) dağıtımın kendi Python paketleriyle derler, `ser2netweb`
komutunu ve dağıtımın init sistemi için bir servis kurar ve onu, verisi dağıtımın bunun için
ayırdığı yerde duran kendine ait bir hesapla çalıştırır. Hiçbiri `ser2net`'i (Corey
Minyard'ın C programı, ilgisiz) sağlamaz, onun yerine geçmez ya da onunla çakışmaz: ikisi
yan yana kurulabilir.

- **CI:** `.github/workflows/distro-packages-2.yml` her tarifi o dağıtımın kendi ağacında
  (commit ya da imaj digest'iyle sabitlenmiş) derler, sonucu kurar ve çalıştırır:
  `ser2netweb --version` ve `--about`, sonra `ser2netweb --healthcheck` yanıt verene kadar
  servisini systemd (bir NixOS VM'i), runit, OpenRC, rc.d ya da launchd altında. İlk işi her
  sağlama toplamını etiketin gerçek tarball'ına karşı denetler. Tarifleri değiştiren pull
  request'ler için, elle (Actions → Distribution packages → Run workflow; isteğe bağlı olarak
  başka bir sürümün etiketiyle, tarifleri önce ona taşır) ve her çarşamba çalışır; merge
  koşulu değildir.
- **Yeni bir sürüm:** etiketi çıkınca `python3 tools/release/bump_recipes_2.py X.Y.Z` sürümü
  ve sağlama toplamlarını her tarife yazar (fetchFromGitHub'ın NAR hash'i, Void'in SHA-256'sı,
  Gentoo'nun Manifest'i ve ebuild adı, FreeBSD'nin distinfo'su, MacPorts'un sağlama
  toplamları) ve revizyonları sıfırlar; `--check` yalnızca karşılaştırır.
  `tests/packaging/test_distro_recipes_2.py` (test takımında) tariflerin tek bir sürümü
  (`ser2netweb/__init__.py`'nin sürümü ya da öncesi), pyproject.toml'un bağımlılıklarını,
  tek bir SHA-256'yı ve boyutu adlandırdığını, `ser2net`'ten de hiçbir şey adlandırmadığını
  denetler.
- **Alt sınırlar ve yerleşik transport:** tarifler güncel sürümü derler; yukarıdaki alt
  sınırlara sahip ilk sürüm 3.0.1'di, bu yüzden nixpkgs'in tarifi `pythonRelaxDeps` gerektirmez.
  pyserial-asyncio-fast'i olmayan dağıtımlarda (Void, Gentoo, MacPorts) tarif bağımlılığı
  dışarıda bırakır ve ser2netweb transport'un yerleşik kopyasıyla çalışır; nixpkgs'te ve
  FreeBSD'de var ve tarifleri ona bağımlıdır. İki modül pyserial-asyncio-fast'ten ve
  Starlette'ten (BSD-3-Clause) kopyalanmış kod içerir; her tarifin lisansı bunu belirtir.

Yukarıdaki tabloda olmayan üç dağıtımın sürümleri (2026-11-13; ✗: alt sınırın
altında):

| | Python | pyserial | pyserial-asyncio-fast | starlette | uvicorn | h11 | websockets | python-multipart | jinja2 | markupsafe | psutil | setuptools |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| Void Linux | 3.14 | 3.5 | **yok** | 1.10.0 | 0.52.4 | 0.16.0 | 17.2 | 0.0.9 ✗ | 3.1.6 | 3.0.4 | 5.9.8 | 80.10.2 |
| Gentoo | 3.14 | 3.5 | **yok** (GURU'da da) | 1.10.0 (~arch) | 0.54.0 | 0.16.0 | 17.4 (~arch) | 0.0.33 (~arch) | 3.1.6 | 3.0.4 | 7.2.2 | 84.2.1 |
| MacPorts | 3.14 | 3.5 (py-serial) | **yok** | 1.10.0 | 0.54.0 | 0.16.0 | 17.2 | 0.0.33 | 3.1.6 | 3.0.4 | 7.2.2 | 84.2.1 |

Oradaki ekler (2026-12-15'te bakıldı): Void'de paho-mqtt 2.1.0 (`python3-paho_mqtt`),
ldap3 2.8.1 ✗, cryptography 48.0.0 ve bcrypt 4.1.2 ✗ var; Authlib, asyncssh ve
smbprotocol yok; Gentoo'da paho-mqtt 2.2.0, ldap3 2.9.1, authlib 1.9.5, cryptography 50.0.2,
asyncssh 2.24.2 ve bcrypt 5.1.0 var, smbprotocol yok; MacPorts'ta Python 3.14 için ldap3
2.9.1, cryptography 48.0.0, asyncssh 2.24.2 ve bcrypt 5.0.0 var, paho-mqtt 2.1.0 yalnızca
Python 3.13'e kadar; Authlib ve smbprotocol yok. FreeBSD'nin `devel/py-setuptools`'u
63.1.0'dır, PEP 639'un lisans alanlarından (setuptools 77) eskidir: port'u derlemeden önce
onları `pyproject.toml`'dan çıkarır ve lisans metinlerini kendisi kurar.

### nixpkgs

- **Dosyalar:** `package.nix`, `pkgs/by-name/se/ser2netweb/package.nix`'tir
  (`buildPythonApplication`, `pyproject = true`, nixpkgs'in `python3Packages`'ı, bir import
  denetimi, `versionCheckHook`); `module.nix`, NixOS modülü `services.ser2netweb`'dir
  (`nixos/modules/services/networking/ser2netweb.nix`: `dialout` grubunda bir sistem
  kullanıcısı `ser2netweb`, `/var/lib/ser2netweb`, sürüm unit'inin sıkılaştırması,
  `listenAddress` / `port` / `openFirewall` / `extraArgs`); `test.nix` onun VM testidir
  (`nixos/tests/ser2netweb.nix`: servis `/healthz`'de yanıt verir, servis kullanıcısı olarak
  `--set-password`, `systemctl reload`). `ci.nix` yalnızca onları CI için sabitlenmiş bir
  nixpkgs'e bağlar.
- **Durum:** nixos-unstable'a karşı derlenir ve denetimlerini geçer (2026-11-11); NixOS
  testi geçer. Her bağımlılık nixpkgs'te var.
- **Derlemek:**
  `nix-build -I nixpkgs=https://github.com/NixOS/nixpkgs/archive/<commit>.tar.gz -E 'with import <nixpkgs> {}; callPackage ./packaging/nix/package.nix {}'`;
  VM testi: `nix-build -I nixpkgs=… packaging/nix/ci.nix -A test` (KVM gerekir).
- **Göndermek** (bir fork'tan NixOS/nixpkgs'e, `master`'a bir pull request):
  1. `maintainers: add haliskilic`: `maintainers/maintainer-list.nix`'te, alfabetik
     sırayla, `haliskilic = { name = "Halis KILIÇ"; github = "haliskilic"; githubId = 16972550; };`
     (e-posta gerekmez);
  2. `ser2netweb: init at X.Y.Z` (tarifin derlediği sürüm): `pkgs/by-name/se/ser2netweb/package.nix` olarak `package.nix`,
     `maintainers = with lib.maintainers; [ haliskilic ];` ile;
  3. `nixos/ser2netweb: init`: yukarıdaki yollarda `module.nix` ve `test.nix` (onların
     `meta.maintainers`'ı da aynı şekilde), modül `nixos/modules/module-list.nix`'te, test
     `nixos/tests/all-tests.nix`'te (`ser2netweb = runTest ./ser2netweb.nix;`) ve güncel
     sürüm notlarında bir satır (`nixos/doc/manual/release-notes/rl-*.section.md`, "New
     Modules");
  4. açmadan önce: dosyalarda `nixfmt`, `nix-build -A ser2netweb -A nixosTests.ser2netweb`,
     açıldıktan sonra da `nixpkgs-review pr <number>`. Pull request'in şablonu neyin test
     edildiğini sorar: yukarıdaki komutları, sonuçlarını ve çalıştıkları sistemi yazın.
  Sonraki sürümler: r-ryantm (nixpkgs'in güncelleme botu) sürüm yükseltmesini kendisi açar.

### Void Linux

- **Dosyalar:** `srcpkgs/ser2netweb/template` (`build_style=python3-pep517`, `dialout`
  grubunda sistem hesabı `_ser2netweb`, `/var/lib/ser2netweb` 0700, xbps-src kurulu meta
  verinin bağımlılıklarını `depends`'e karşı denetlediği için pyserial-asyncio-fast'i
  `pyproject.toml`'dan çıkaran bir `post_patch`, testlerden üçünü çalıştıran bir
  `do_check`), runit servisi `files/ser2netweb/run` (oradaki `conf`,
  `SER2NETWEB_BIND_IP` / `SER2NETWEB_PORT`'u export edebilir ya da `OPTS`'u ayarlayabilir) ve
  `INSTALL.msg`; `srcpkgs/python3-python-multipart` (0.0.9'dan bir güncelleme).
- **Durum:** void-packages'in 2026-11-13 tarihli master'ında `xbps-src -s -Q` ile (Void'in
  CI'ı gibi katı; denetimler dahil) derlenir, xlint temiz; kurulur ve runit altında çalışır.
  **Void'de eksik:** 0.0.9'dan yeni python-multipart (onunla birlikte güncellendi) ve
  `python3-pyserial-asyncio-fast` (dışarıda bırakıldı: yerleşik transport); Authlib (OIDC
  eki), asyncssh (SFTP) ve smbprotocol (SMB) paketlenmemiş, ldap3 2.8.1.
- **Derlemek:** `git clone https://github.com/void-linux/void-packages`,
  `packaging/void/srcpkgs/*`'i onun `srcpkgs/`'ına kopyalayın, sonra `./xbps-src binary-bootstrap`,
  `./xbps-src -Q pkg ser2netweb`, `sudo xbps-install -R hostdir/binpkgs ser2netweb` ve
  `sudo ln -s /etc/sv/ser2netweb /var/service/`.
- **Göndermek** (bir fork'tan void-linux/void-packages'e bir pull request): paket başına bir
  commit, bu sırayla, Void'in konu satırlarıyla: `python3-python-multipart: update to
  0.0.33.` ve `New package: ser2netweb-X.Y.Z`. Void yeni paketlerin çalışırken test edilmesini ister (nasıl yapıldığını yazın) ve
  onların yazılımın yazarından başka biri tarafından gönderilmesini tercih eder: pull request
  ser2netweb'in neden uygun olduğunu söylemeli ("System": bir sistem servisi) ve bir Void
  kullanıcısı daha iyi bir bakımcı olabilir. `maintainer=` satırları bu projenin bakımcısını
  adlandırır; paketi başka biri sahiplenirse onları değiştirin.

### Gentoo (GURU)

- **Dosyalar:** `net-misc/ser2netweb` (EAPI 8, `DISTUTILS_USE_PEP517=setuptools` ile
  `distutils-r1`, bir OpenRC init betiği ve conf.d, bir systemd unit'i, ekler için
  `optfeature`, `metadata.xml`, DIST satırıyla `Manifest`), `acct-user/ser2netweb` (ev dizini
  `/var/lib/ser2netweb` 0700, gruplar `dialout` ve `uucp`: systemd'nin ve diğer udev
  kurallarının altında seri portların grupları) ve `acct-group/ser2netweb` (GURU'nun
  hesaplarındaki gibi dinamik id'ler). Ne ::gentoo'da ne GURU'da olan pyserial-asyncio-fast
  dışarıda bırakılır (yerleşik transport).
- **Durum:** `gentoo/stage3`'te 2026-11-12 tarihli portage snapshot'ıyla overlay'den
  `emerge --oneshot net-misc/ser2netweb` (USE=-test); `pkgcheck scan` hata ya da uyarı vermez; OpenRC
  servisi başlar, yeniden yüklenir ve durur. GURU yalnızca `~amd64`'tür; Gentoo'nun
  Starlette'i, websockets'i ve python-multipart'ı da öyle.
- **Derlemek:** `packaging/gentoo`'yu bir overlay yapın (`profiles/repo_name`,
  `masters = gentoo` ve `thin-manifests = true` ile `metadata/layout.conf`), onu
  `/etc/portage/repos.conf`'a ekleyin, onun için `~amd64`'ü kabul edin, sonra
  `emerge --ask net-misc/ser2netweb` ve overlay'de `pkgcheck scan`.
- **Göndermek:** GURU katkıcılarının commit'lerini `dev` dalında alır
  (`git.gentoo.org/repo/proj/guru.git`); güvenilir katkıcıları incelenmiş işi `master`'a
  taşır. Bakımcının yapacakları: [GURU'nun katkıcılar için
  bilgilerini](https://wiki.gentoo.org/wiki/Project:GURU/Information_for_Contributors)
  okumak, `#gentoo-guru`'da (Libera.Chat) ya da gentoo-guru e-posta listesinde bir SSH
  anahtarıyla erişim istemek, commit'leri bir OpenPGP anahtarıyla ve gerçek adla bir
  `Signed-off-by:` satırıyla imzalamak (GLEP 76), sonra `pkgcheck scan --commits` ve
  `pkgdev manifest`'ten sonra üç paketi `dev`'e commit etmek (`acct-group/ser2netweb: new package,
  add 0`, `acct-user/ser2netweb: new package, add 0`, `net-misc/ser2netweb: new package, add
  X.Y.Z`). Meta veri bu projenin bakımcısını adlandırır.

### FreeBSD ports

- **Dosyalar:** `net/ser2netweb` (`Makefile`: `USES=python`, `USE_PYTHON=autoplist noflavors
  pep517`, `USE_GITHUB`, ports ağacından bağımlılıklar, seçenek olarak ekler (varsayılan
  olarak yalnızca MQTT açık);
  `distinfo`, `pkg-descr`, rc.d betiği `files/ser2netweb.in` (daemon(8), `reload`
  ser2netweb'e SIGHUP gönderir, web arayüzünün adresi için `ser2netweb_env`),
  `files/pkg-message.in`) ve port'un ports ağacının `UIDs` ve `GIDs` dosyalarında gerektirdiği
  satırlar (`packaging/freebsd/UIDs`, `GIDs`): kullanıcı ve grup `ser2netweb`, 407
  (2026-11-13'te boştu), ev dizini `/var/db/ser2netweb` ve `dialer`'a (`/dev/cua*`'ın grubu)
  eklenen `ser2netweb`.
- **Durum:** FreeBSD 14.5'te 2026-11-13 tarihli ports ağacıyla `make package`,
  `check-plist`, `make test` ve `portlint -AC`; paket kurulur, `service ser2netweb start` /
  `reload` / `stop` çalışır. Her bağımlılık ports ağacında var. poudriere testport CI'da
  çalıştırılmadı (her bağımlılığı kaynaktan derler); göndermeden önce çalıştırın.
- **Derlemek** (FreeBSD 14'te root olarak): bir ports ağacı (`git clone --depth 1
  https://git.FreeBSD.org/ports.git /usr/ports`), `packaging/freebsd/UIDs` ve `GIDs`
  satırları `/usr/ports/UIDs` ve `GIDs` içine (id'ye göre sıralı; `dialer`'ınkine
  `,ser2netweb` ekleyin), `cp -R packaging/freebsd/net/ser2netweb /usr/ports/net/`, sonra
  onun içinde `portlint -AC`, `make
  DEVELOPER=yes package` (ya da `poudriere testport -j <jail> -o net/ser2netweb`) ve `pkg add
  work/pkg/ser2netweb-*.pkg`.
- **Göndermek:** bugs.freebsd.org'da bir hesapla (bakımcı açar), Ports & Packages →
  Individual Port(s) altında, `[NEW PORT] net/ser2netweb: Serial-to-network
  bridge with a web UI` başlıklı yeni bir hata kaydı; ports ağacının `main`'ine karşı
  `net/ser2netweb`'i, `net/Makefile`'a `SUBDIR += ser2netweb`'i ve `UIDs` / `GIDs`
  satırlarını ekleyen tek bir `git format-patch` ile; poudriere testport log'unu ekleyin
  (amd64, bir 14.x ve bir 15.x jail'i). Bir committer hesaba başka bir boş id verebilir.
  `MAINTAINER=`, port için hata bildirimlerinin gittiği adrestir.

### MacPorts

- **Dosyalar:** `net/ser2netweb/Portfile` (github ve python PortGroup'ları,
  `python.default_version 314`, py314 port'larına `depends_lib`, kullanıcı `_ser2netweb`,
  `/opt/local/var/db/ser2netweb` 0700, o kullanıcı olarak çalışan bir launchd başlangıç
  öğesi, `ldap`, `sftp` ve `tls` variant'ları).
- **Durum:** `port lint --nitpick` temiz, macOS 26'da (arm64) MacPorts 2.12.7 ile
  `port install`; `port load` onu launchd altında başlatır. **MacPorts'ta eksik:**
  `py-pyserial-asyncio-fast` (dışarıda bırakıldı: yerleşik transport); `py-authlib` (OIDC
  variant'ı yok); `py-smbprotocol` (SMB variant'ı yok); `py314-paho-mqtt` (`py-paho-mqtt`
  yalnızca Python 3.10'dan 3.13'e kadar var: 3.14'ü alana kadar MQTT variant'ı yok).
- **Derlemek:** MacPorts'u kurun, `/opt/local/etc/macports/sources.conf`'ta
  `rsync://…` satırının üstüne `file:///path/to/packaging/macports`'u koyun, o klasörde
  `portindex` çalıştırın, sonra `port lint --nitpick ser2netweb`, `sudo port install ser2netweb` ve `sudo
  port load ser2netweb`.
- **Göndermek** (bir fork'tan macports/macports-ports'a bir pull request): tek commit,
  `ser2netweb: new port, version X.Y.Z`, Portfile aynı yolda; pull request'in şablonu test
  edilen macOS ve Xcode sürümlerini ve `port lint --nitpick` / `sudo port -vst install`'u
  sorar. Bakımcı GitHub kullanıcı adıyla (`@haliskilic`) `openmaintainer` ile birlikte verilir.

## conda-forge

`packaging/conda-forge/recipe.yaml`, conda-forge'un staged-recipes'inin kabul ettiği
rattler-build v1 biçimindeki tariftir (orada `recipes/ser2netweb/recipe.yaml`, yamasıyla
birlikte); PyPI'daki en yeni sürüm içindir. Yukarıdaki tariflerden farklı olarak PyPI'ın
sdist'ini derler; conda-forge'un tercih ettiği resmî kaynak odur (testleri yoktur; onların
yerine tarifin kendi testleri çalışır).

- **Dosyalar:** `recipe.yaml` (conda-forge'un `python_min`'i üzerinde `noarch: python`, giriş
  noktası olarak konsol betiği `ser2netweb`, `pyproject.toml`'un bağımlılıkları alt
  sınırlarıyla, eklerin paketleri kendi alt sınırlarıyla `run_constraints` olarak,
  `pyproject.toml`'un `license-files`'ındaki her lisans dosyası, bakımcı `haliskilic`) ve
  o bağımlılığı `pyproject.toml`'dan çıkaran
  `0001-Leave-out-pyserial-asyncio-fast.patch`: conda-forge'da o yok, ser2netweb transport'un
  yerleşik kopyasıyla çalışır ve `pip check` de böylece uyuşur. conda-forge'un `python_min`'i
  3.11'dir, bu yüzden Python 3.10 backport'ları (exceptiongroup, taskgroup) gerekmez. Bir
  conda kurulumu, pip kurulumu gibi, verisini kullanıcının veri klasöründe tutar.
- **Testleri:** en eski ve en yeni Python'da import'lar ve `pip check`,
  `ser2netweb --version`, `--about` ve `--help`.
- **CI:** `.github/workflows/conda-forge.yml`, digest'iyle sabitlenmiş bir Miniforge
  container'ında: conda-forge'un linter'ı (`conda-smithy recipe-lint --conda-forge`),
  conda-forge'un pinning'iyle (`conda-forge-pinning`) conda-forge'a karşı `rattler-build build`
  (yukarıdaki testleri çalıştırır), sonra yeni bir ortama kurulan derlenmiş paket,
  `--set-password` ve `/healthz`'ye yanıt veren bir başlatma. Tarifi değiştiren bir pull
  request için, elle ve her salı; merge koşulu değildir. `tests/packaging/test_conda_recipe.py`
  (test takımında) tarifi `pyproject.toml`'a karşı denetler.
- **Yerelde derlemek:** `rattler-build build --recipe packaging/conda-forge/recipe.yaml
  --variant-config <conda-forge-pinning's conda_build_config.yaml>` (pinning'in kanalı
  conda-forge'dur).
- **Göndermek:** bir fork'tan conda-forge/staged-recipes'e, iki dosyayla
  `recipes/ser2netweb/`'i ekleyen bir pull request; şablonundaki kontrol listesi, sonra Python
  ekibinden inceleme isteyen bir yorum (`@conda-forge/help-python, ready for review!`; ilk
  katkısını yapan biri bunu bottan ister: `@conda-forge-admin, please ping team`).
  Birleştirildikten sonra conda-forge, bakımcının içinde olduğu
  `conda-forge/ser2netweb-feedstock` feedstock'unu oluşturur; onun botu her yeni PyPI sürümü
  için bir pull request açar. Orada değişenleri buraya geri kopyalayın.
