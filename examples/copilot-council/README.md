# Copilot ile Codex ve Claude’u aynı kararda buluştur

Copilot sohbetin açıksa [hazır mesajı kopyalayıp sohbete yapıştır](#copilot-sohbetine-tek-mesaj-gönder).

## Önce devbox rollerini gör

**Container’daki Bash terminalinde** `devbox-toolkit roles` çalıştır. Her rol için Codex, Claude ve Copilot sütunlarını görürsün. `present` o kullanıcının rol dosyasının bulunduğunu, `missing` eksik olduğunu gösterir. Eksik rolleri aşağıdaki ilk kurulum adımında kurabilirsin.

**Zaten bir sohbetteysen** boş giriş satırına önce `!` yaz, ardından `devbox-toolkit roles` yazıp Enter’a bas. Üç CLI’da da aynı tablo açılır. Tek bir aracın rollerini görmek için aşağıdaki komutları kullan.

| Açık olan sohbet | Sohbete yaz | Ne görürsün? |
| --- | --- | --- |
| Codex | `!devbox-toolkit roles --cli codex` | Codex için kurulu devbox rol dosyaları. `/agents` oturumlar arasında geçiş yapar. |
| Claude Code | `!devbox-toolkit roles --cli claude` | Claude için kurulu devbox rol dosyaları. Güncel Claude sürümünde `/agents` rol tanımlarını yönetme hakkında bilgi verir. |
| GitHub Copilot CLI | `/agent` veya `!devbox-toolkit roles --cli copilot` | `/agent` bir rol seçmek için menüyü, ikinci komut devbox rol tablosunu açar. `/agents` ve `/subagents` alt ajan ayarlarını gösterir. |

Örneğin, bitmiş bir değişikliği inceletmek için **`devbox-reviewer`** kullanılır. Diğer roller `devbox-researcher` (araştırma), `devbox-architect` (tasarım), `devbox-coder` (uygulama) ve `devbox-refactorer` (davranışı koruyarak iyileştirme). Sohbete “Son değişiklikleri devbox-reviewer ile incele” yazabilirsin. [Codex CLI](https://developers.openai.com/codex/cli/) · [Claude Code alt ajanları](https://code.claude.com/docs/en/sub-agents) · [Copilot komutları](https://docs.github.com/en/copilot/reference/copilot-cli-reference/cli-command-reference)

## Copilot sohbetine tek mesaj gönder

Devbox içinde Copilot zaten açıksa aşağıdaki mesajı doğrudan **sohbete** yapıştır. Örnek ölçümleri mesajda veriyorsun. Copilot bunları dosyaya kaydedip iki katılımcıya aynı kanıtı gönderecek. Bu örnek, seçtiğin sağlayıcılarda üç turda toplam en fazla altı katılımcı çağrısına izin verir.

```text
agent-council iş akışını kullan. Koordinatör sen ol, Codex ve Claude katılımcı olsun.
Birlikte şu kararı verin: Sipariş CSV'sini HTTP isteği sırasında mı üretelim,
arka planda mı hazırlayalım, yoksa rapora göre iki yöntemi de mi kullanalım?

Bunlar örnek ölçümler ve gereksinimler:
- Günde 100 CSV isteğinin 95'i 2 saniyede, 5'i 45 saniyede tamamlanıyor.
- HTTP geçidi 30 saniyede bağlantıyı kapatıyor.
- Bir arka plan işçisi var. Dosya saklama ve indirme bildirimi henüz yok.
- Küçük rapor hemen indirilebilmeli. Büyük rapor için kullanıcı isteği tekrarlamamalı.

Devbox içinde /workspace altında bu deneme için yeni bir klasör oluştur.
Verdiğim ölçümleri olcumler.md olarak kaydet. Soruyu, kısıtları, kabul ölçütlerini
ve yanıt dilinin Türkçe olduğunu brief.md dosyasına yaz.
Bütün görüşmeyi bu klasörden yürüt. Codex ve Claude'un otomatik katılabildiğini
kontrol et. İkisi de hazırsa aynı brief ve ölçümlerle üç turda en fazla 6 çağrı kullan.
Biri otomatik katılamıyorsa nedenini bildir ve çağrı harcamadan dur.

İlk turda bağımsız görüşlerini al. İkinci turda önerileri birbirlerine incelet.
Sonra tek bir karar metnini ikisine de oylat. Son mesajında her birinin önerisini,
çapraz değerlendirmesini ve oy gerekçesini kendi sözlerinden kısa alıntılarla göster.
Kararın durumunu, kalan itirazları ve decision.md dosyasının tam yolunu ver.
Yalnızca karar istiyorum. Uygulama kodu yazma.
```

Copilot `manual` görünse de bu örnekte koordinatör olabilir. Otomatik oy verebilmesi gereken katılımcılar Codex ve Claude. Üçüncü bir katılımcı, örneğin OpenCode, istiyorsan mesajdaki listeyi `codex,claude,opencode` ve çağrı bütçesini **9** olarak değiştir. Her katılımcı hakkındaki güncel uygunluğu örnek klasöründen çalışan `devbox-council list` belirler.

## Copilot’u ilk kez açıyorsan

Devbox çalışırken bilgisayarındaki terminalden `docker exec -it ai-devbox bash` ile bağlan. Container içinde aşağıdaki komutları çalıştır. İlk komut rolleri ve skill’leri bu kullanıcının kalıcı home dizinine kurar. Daha önce kurduysan doğrudan `copilot` ile sohbeti açabilirsin. [Devbox kurulumu](../../README.md#quick-start)

```bash
devbox-toolkit install --cli all
codex login status
claude auth status
copilot
```

Gerekiyorsa container içinde Codex için `codex login --device-auth`, Claude için `claude auth login`, Copilot için `copilot login --device-code` ile oturum aç. Copilot terminal komutları için onay isterse çalıştıracağı komutu görüp onaylayabilirsin.

## Sonucu oku

Copilot’un son mesajında iki katılımcının sözlerini, oylarını ve `decision.md` yolunu görürsün. `agreed` ikisinin de aynı metni koşulsuz kabul ettiğini, `needs_user_decision` karara bağlanacak bir itiraz kaldığını, `blocked` ise görüşmenin tamamlanamadığını belirtir.

Sonucu sohbetten incelemek için “Bu görüşmenin karar dosyasını aç. Codex ve Claude'un ayrı oylarını ve kaynak dosyalarını göster” yazabilirsin. Bash’ten incelemeyi tercih edersen görüşmenin oluşturulduğu örnek klasöründe `devbox-council status decisions/<görüşme-kimliği>` çalıştır. Tam oylar görüşme klasöründeki `codex-vote.json` ve `claude-vote.json` dosyalarındadır.

Eski bir görüşmede son oy kaydedilmişse ve tek hata geçerli JSON’un Markdown kod bloğu içinde gelmesiyse, aynı örnek klasöründe `devbox-council recheck-vote decisions/<görüşme-kimliği>` saklanan oyu yeni çağrı harcamadan doğrular.
