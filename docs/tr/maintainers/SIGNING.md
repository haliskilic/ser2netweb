**🌐 [Türkçe](SIGNING.md) · [English](../../maintainers/SIGNING.md)**

# Windows exe'sinin kod imzası

İmzasız bir `ser2netweb-windows-x64.exe` ilk çalıştırmada Windows SmartScreen'in uyarmasına
yol açar ("Windows protected your PC") ve bazı antivirüs ürünleri onu daha kolay işaretler.
Sürüm iş akışı exe'yi **bir imzalama servisi yapılandırılmışsa** imzalar; yoksa sürümler
eskisi gibi imzasız kalır — yine de `SHA256SUMS` ve derleme kaynağı imzasıyla (build
provenance) doğrulanabilirler (aşağıda).

İmzalama yalnızca sürüm etiketlerinde (pull request'lerde, `main`'de ya da bir sürümün
dry run'ında değil), `release.yml`'in `ci.yml` üzerinden çalıştırdığı
`.github/workflows/standalone.yml` içinde, exe test edilip yayımlanmadan önce yapılır; iş
akışı ardından imzanın geçerli olduğunu denetler. Kod imzalama anahtarları artık düz bir
`.pfx` dosyasında tutulamaz (CA/Browser Forum kuralları 2023'ten beri bir donanım ya da bulut
anahtar deposu ister); bu yüzden desteklenen iki seçenek de bulut imzalama servisleridir.
Her sağlayıcının uygunluk koşullarını ve fiyatlarını kendiniz kontrol edin — kimin uygun
olduğuna onlar karar verir.

İş akışı (`standalone.yml`, en üst düzeyinde) ve onu `ci.yml` ile `release.yml`'de çağıran
işler zaten `actions: read` verir — SignPath action'ı derleme artifact'ini indirmek için `GITHUB_TOKEN`'ı
connector'ına verir; bu, public bir depoda bile bu yetkiyi gerektirir. Exe bir sürüm kaynağı
(version resource) ve ser2netweb simgesini taşır; böylece Explorer'ın *Ayrıntılar* sekmesi
ürünü, yayımcıyı ve sürümü gösterir (SmartScreen ve UAC, exe imzalanana kadar yine "Unknown
publisher" der). İmzalama *tesisatını* (sürüm kaynağı + verify/copy adımları) bir hesap
olmadan, iş akışını elle çalıştırarak prova edebilirsiniz: **Actions →
Standalone → Run workflow**, **sign_dry_run** işaretli (yalnızca `WINDOWS_SIGNING`
değişkeni boşken, bir sağlayıcı ayarlanmadan önce çalışır). Exe'yi runner'da geçici,
self-signed bir sertifikayla imzalar ve imzanın geçerli olduğunu denetler. Sağlayıcıyı
denemez; bu yüzden hesabınızın değil, yalnızca adımların bir smoke testidir.

Birini seçin ve deponun **Settings → Secrets and variables → Actions** bölümünü ayarlayın.
`release.yml` `ci.yml`'e bu dört secret'ı adlarıyla verir, başkasını vermez (`AZURE_TENANT_ID`,
`AZURE_CLIENT_ID`, `AZURE_CLIENT_SECRET`, `SIGNPATH_API_TOKEN`); `ci.yml` de onları standalone
iş akışına yalnızca bir sürüm derlemesi için iletir. Başka bir secret gerektiren bir imzalama
kurulumunun onu üç dosyanın hepsine eklemesi gerekir: `release.yml`'in `ci` işi, `ci.yml`'in
`workflow_call` secret'ları ve `standalone` işi, ve `standalone.yml`'in bildirdiği
`secrets:`.

## Seçenek A — SignPath

1. Bir SignPath aboneliği edinin. SignPath Foundation'ın açık kaynak projelere yönelik
   ücretsiz programı (<https://signpath.org>) ser2netweb'e açık değil: koşulları "without
   commercial dual-licensing" OSI onaylı bir lisans ister, ser2netweb'in ise ticari bir
   lisansı da var (`COMMERCIAL_LICENSE.md`). Tek lisansı AGPL-3.0 olan bir fork başvurabilir.
2. SignPath'te: bir proje (ör. `ser2netweb`), bir artifact yapılandırması (artifact
   configuration) ve bir imzalama politikası (signing policy; ör. `release-signing`); GitHub
   deposunu güvenilir bir derleme sistemi (trusted build system) olarak bağlayın ve CI için
   bir API token'ı oluşturun.
   - İş akışı exe'yi `actions/upload-artifact` ile yükler, o da onu **zip'ler**; bu yüzden
     artifact yapılandırmasının kökü `ser2netweb.exe`'yi içeren bir `<zip-file>` olmalıdır
     (çıplak bir `<pe-file>` değil; 2.9.x'e kadar `ser2net.exe`: mevcut bir yapılandırmanın
     yeni adı alması gerekir), ör.
     ```xml
     <artifact-configuration xmlns="http://signpath.io/artifact-configuration/v1">
       <zip-file>
         <pe-file path="ser2netweb.exe">
           <authenticode-sign/>
         </pe-file>
       </zip-file>
     </artifact-configuration>
     ```
   - Bir sürüm politikası imzalamadan önce SignPath'te genellikle bir **elle onay** ister.
     İş akışı bunu 30 dakikaya kadar bekler (`wait-for-completion-timeout-in-seconds`);
     onaylayanlarınız daha yavaşsa bu süreyi artırın.
3. Depo **değişkenleri**: `WINDOWS_SIGNING` = `signpath`,
   `SIGNPATH_ORGANIZATION_ID`, `SIGNPATH_PROJECT_SLUG`, `SIGNPATH_POLICY_SLUG`.
   **Secret**: `SIGNPATH_API_TOKEN`.

İş akışı imzasız exe'yi bir artifact olarak yükler, SignPath'e gönderir, imzalı dosyayı
(dönen zip'ten çıkarılarak) bekler ve onu yayımlar.

## Seçenek B — Azure Artifact Signing (Microsoft, aylık ücretli)

Eski adı *Trusted Signing*; iş akışı yeni adıyla `Azure/artifact-signing-action`'ı kullanır
(commit SHA'sıyla sabitlenmiş).

1. Azure'da bir Artifact Signing hesabı ve bir sertifika profili (public trust) oluşturun;
   kimin uygun olduğuna oradaki kimlik doğrulaması karar verir.
2. Bir uygulama (service principal) kaydedin ve ona hesapta *Trusted Signing Certificate
   Profile Signer* rolünü verin.
3. Depo **değişkenleri**: `WINDOWS_SIGNING` = `azure`, `AZURE_SIGNING_ENDPOINT`
   (ör. `https://weu.codesigning.azure.net/`), `AZURE_SIGNING_ACCOUNT`,
   `AZURE_SIGNING_PROFILE`. **Secret'lar**: `AZURE_TENANT_ID`, `AZURE_CLIENT_ID`,
   `AZURE_CLIENT_SECRET`.

Bir client secret uzun yaşar ve yenilenene (rotate) kadar her yerden çalışır. Azure'un
workload identity federation'ı (yalnızca bu deponun sürüm etiketlerine güvenen, hiç secret
içermeyen bir federated credential) daha iyi seçimdir, ama imzalayan işte `id-token: write`
gerektirir. `standalone.yml` bunu isteyemez: CI aynı iş akışını her pull request için
çalıştırır ve çağıranın verdiğinden fazlasını isteyen bir reusable workflow başlamadan
başarısız olur. İmzalama adımını `release.yml`'in bir işine taşımak buna izin verirdi;
`WINDOWS_SIGNING` = `azure` ayarlamadan önce bunu yapın ya da secret'ı kısa ömürlü tutun.

## Bir sürümü doğrulamak

- İmza (Windows PowerShell): `Get-AuthenticodeSignature .\ser2netweb-windows-x64.exe`
- Sağlama toplamları: `sha256sum -c SHA256SUMS --ignore-missing` (Linux) ya da
  `Get-FileHash .\ser2netweb-windows-x64.exe` (`SHA256SUMS` ile karşılaştırın)
- Derleme kaynağı imzası (üç çalıştırılabilir dosya, GitHub CLI gerekir):
  `gh attestation verify ser2netweb-windows-x64.exe -R haliskilic/ser2netweb`; dosyayı sürüm
  iş akışının yaptığını da şart koşmak için
  `--signer-workflow haliskilic/ser2netweb/.github/workflows/release.yml` ekleyin (yalnızca
  onun etiket çalıştırmaları onay (attestation) üretir)
- Docker imajı: `gh attestation verify oci://ghcr.io/haliskilic/ser2netweb:X.Y.Z -R haliskilic/ser2netweb`
  (3.0.0 ve sonrası; 2.9.x'e kadarki imaj adı `ghcr.io/haliskilic/ser2net` artık yok, bu
  yüzden o adla çekilecek ya da doğrulanacak bir şey yok; yalnızca orada yayımlanmış olan 2.x
  imajları da artık doğrulanamaz).
  `:X.Y` ve `:latest`, son sürümün daha yeni bir taban imaj üzerindeki haftalık yeniden
  derlemesini gösterebilir (docs/tr/DOCKER.md); o derlemenin onayını `release.yml` değil,
  `.github/workflows/image-refresh.yml` üretir
