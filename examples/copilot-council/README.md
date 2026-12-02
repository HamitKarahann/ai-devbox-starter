# Copilot ile .NET hava tahmini API’si oluştur

## Copilot sohbetine tek mesaj gönder

Devbox içinde açık olan **Copilot sohbetine** şu mesajı yapıştır:

```text
/workspace altında yeni bir klasörde WeatherForecastApi adında bir .NET 10 Minimal API oluştur.
GET /weatherforecast şu örnek tahmini JSON olarak döndürsün:
{"city":"Ankara","temperatureC":18,"summary":"Güneşli"}

Projeyi derle. Devbox içinde 0.0.0.0 üzerinde, Compose’un yayımladığı boş bir portta çalıştır (örneğin 3001).
Adrese gerçek bir GET isteği gönder. HTTP 200 ve beklenen JSON’u doğrulayınca
projeyi nerede oluşturduğunu ve tarayıcımda açabileceğim adresi göster.
```

Copilot 3001’i kullanırsa bilgisayarındaki tarayıcıda `http://localhost:3001/weatherforecast` adresini aç. Başka bir port kullanırsa son mesajındaki adresi aç.

Copilot’u ilk kez açmak için bilgisayarındaki terminalden `docker exec -it ai-devbox bash` ile devbox’a gir, ardından `copilot` yaz. [Devbox kurulumu](../../README.md#quick-start)

<details>
<summary>Aynı örnekte Codex ve Claude da görüş versin</summary>

Mesajın sonuna şunu ekle: “API’yi yazmadan önce Codex ve Claude’a bu yanıtı nasıl test edeceklerini sor. İkisi de otomatik katılabiliyorsa `agent-council` ile en fazla altı çağrı kullan. Ardından projeyi oluşturup çalıştır ve gerçek sonucu göster.”

</details>

<details>
<summary>Devbox rollerini nasıl görürüm?</summary>

**Container’daki Bash terminalinde** `devbox-toolkit roles` çalıştır. Her rol için Codex, Claude ve Copilot sütunlarını görürsün. `present` o kullanıcının rol dosyasının bulunduğunu, `missing` eksik olduğunu gösterir. Rol dosyalarını kurmak için container içinde `devbox-toolkit install --cli all` çalıştırabilirsin.

**Zaten bir sohbetteysen** boş giriş satırına önce `!` yaz, ardından `devbox-toolkit roles` yazıp Enter’a bas. Üç CLI’da da aynı tablo açılır. Tek bir aracın rollerini görmek için aşağıdaki komutları kullan.

| Açık olan sohbet | Sohbete yaz | Ne görürsün? |
| --- | --- | --- |
| Codex | `!devbox-toolkit roles --cli codex` | Codex için kurulu devbox rol dosyaları. `/agents` oturumlar arasında geçiş yapar. |
| Claude Code | `!devbox-toolkit roles --cli claude` | Claude için kurulu devbox rol dosyaları. Güncel Claude sürümünde `/agents` rol tanımlarını yönetme hakkında bilgi verir. |
| GitHub Copilot CLI | `/agent` veya `!devbox-toolkit roles --cli copilot` | `/agent` bir rol seçmek için menüyü, ikinci komut devbox rol tablosunu açar. `/agents` ve `/subagents` alt ajan ayarlarını gösterir. |

Örneğin, bitmiş bir değişikliği inceletmek için **`devbox-reviewer`** kullanılır. Diğer roller `devbox-researcher` (araştırma), `devbox-architect` (tasarım), `devbox-coder` (uygulama) ve `devbox-refactorer` (davranışı koruyarak iyileştirme). Sohbete “Son değişiklikleri devbox-reviewer ile incele” yazabilirsin. [Codex CLI](https://developers.openai.com/codex/cli/) · [Claude Code alt ajanları](https://code.claude.com/docs/en/sub-agents) · [Copilot komutları](https://docs.github.com/en/copilot/reference/copilot-cli-reference/cli-command-reference)

</details>
