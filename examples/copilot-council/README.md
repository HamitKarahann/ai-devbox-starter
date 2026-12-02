# Copilot ile Codex ve Claude’a danışarak .NET hava tahmini API’si oluştur

## Copilot sohbetine tek mesaj gönder

Devbox içinde açık olan **Copilot sohbetine** şu mesajı yapıştır:

```text
Koordinatör sen ol. /workspace altında yeni bir klasör aç. Hedefimiz WeatherForecastApi
adında küçük bir .NET 10 projesi. GET /weatherforecast şu sabit JSON’u döndürsün:
{"city":"Ankara","temperatureC":18,"summary":"Güneşli"}

Kodu yazmadan önce agent-council ile hem Codex’e hem Claude’a ayrı ayrı sor:
“Bu tek uç nokta için Minimal API mi, controller mı daha uygun? Neden? Nasıl test edelim?”
Önce bu klasörde devbox-council list ile ikisini de kontrol et. Biri otomatik
katılamıyorsa sebebini bildirip dur. Görüşme için üç turda en fazla altı çağrı kullan.
Önce bağımsız önerilerini al, sonra birbirlerinin gerekçelerini değerlendirsinler.
Son turda aynı yaklaşım ve test planına oy versinler. Her birinin gerekçesini
kendi sözleriyle kısaca alıntıla, oyunu ve karar dosyasının yolunu göster.

Yalnızca sonuç agreed ise uygulama aşamasına geç. Seçilen yaklaşımla çalışan projeyi teslim et.
Devbox’ta 0.0.0.0 üzerinde Compose’un yayımladığı boş bir portu kullan (örneğin 3001).
Gerçek bir GET isteğiyle HTTP 200’ü ve JSON’u doğrula, tarayıcı adresini ver.
Görüşme yarıda kalırsa engeli, anlaşamazlarsa kalan itirazı bildirip dur.
```

Copilot 3001’i kullanırsa bilgisayarındaki tarayıcıda `http://localhost:3001/weatherforecast` adresini aç. Başka bir port kullanırsa son mesajındaki adresi aç.

Güncel global roller kuruluysa bu mesajda ajan adlarını tekrarlaman gerekmez. Codex ve Claude tasarıma oy verir. Ardından Copilot kendi `devbox-coder` ajanına uygulamayı verir ve ayrı bir `devbox-reviewer` ile son değişikliği inceletir. Son raporda iki ajanın ne yaptığını ve gerçek HTTP kontrolünün sonucunu görebilirsin. Roller çağrılamıyorsa koordinatör hangi adımın engellendiğini bildirir.

Copilot’u ilk kez açmak için bilgisayarındaki terminalden `docker exec -it ai-devbox bash` ile devbox’a gir, ardından `copilot` yaz. [Devbox kurulumu](../../README.md#quick-start)

<details>
<summary>Devbox rollerini nasıl görürüm?</summary>

**Container’daki Bash terminalinde** `devbox-toolkit roles` çalıştır. Her rol için dokuz CLI’ın sütununu görürsün. `present` o kullanıcının rol dosyasının bulunduğunu, `missing` eksik olduğunu gösterir. Bir kez `devbox-toolkit install --cli all` çalıştırıp yeni bir sohbet aç.

**Zaten bir sohbetteysen** boş giriş satırına önce `!` yaz, ardından `devbox-toolkit roles` yazıp Enter’a bas. Üç CLI’da da aynı tablo açılır. Tek bir aracın rollerini görmek için aşağıdaki komutları kullan.

| Açık olan sohbet | Sohbete yaz | Ne görürsün? |
| --- | --- | --- |
| Codex | `!devbox-toolkit roles --cli codex` | Codex için kurulu devbox rol dosyaları. `/agents` oturumlar arasında geçiş yapar. |
| Claude Code | `!devbox-toolkit roles --cli claude` | Claude için kurulu devbox rol dosyaları. Güncel Claude sürümünde `/agents` rol tanımlarını yönetme hakkında bilgi verir. |
| GitHub Copilot CLI | `/agent` veya `!devbox-toolkit roles --cli copilot` | `/agent` bir rol seçmek için menüyü, ikinci komut devbox rol tablosunu açar. `/agents` ve `/subagents` alt ajan ayarlarını gösterir. |

Örneğin, bitmiş bir değişikliği inceletmek için **`devbox-reviewer`** kullanılır. Diğer roller `devbox-researcher` (araştırma), `devbox-architect` (tasarım), `devbox-coder` (uygulama) ve `devbox-refactorer` (davranışı koruyarak iyileştirme). Sohbete “Son değişiklikleri devbox-reviewer ile incele” yazabilirsin. [Codex CLI](https://developers.openai.com/codex/cli/) · [Claude Code alt ajanları](https://code.claude.com/docs/en/sub-agents) · [Copilot komutları](https://docs.github.com/en/copilot/reference/copilot-cli-reference/cli-command-reference)

</details>
