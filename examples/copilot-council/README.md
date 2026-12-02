# Copilot ile Codex ve Claude’u aynı kararda buluştur

## Önce devbox rollerini gör

**Container’daki Bash terminalinde** `devbox-toolkit roles` çalıştır. Her rol için Codex, Claude ve Copilot sütunlarını görürsün. `present` o kullanıcının rol dosyasının bulunduğunu, `missing` eksik olduğunu gösterir. Eksik rolleri 2. adımda kurabilirsin.

**Zaten bir sohbetteysen** boş giriş satırına önce `!` yaz, ardından `devbox-toolkit roles` yazıp Enter’a bas. Üç CLI’da da aynı tablo açılır. Tek bir aracın rollerini görmek için aşağıdaki komutları kullan.

| Açık olan sohbet | Sohbete yaz | Ne görürsün? |
| --- | --- | --- |
| Codex | `!devbox-toolkit roles --cli codex` | Codex için kurulu devbox rol dosyaları. `/agents` oturumlar arasında geçiş yapar. |
| Claude Code | `!devbox-toolkit roles --cli claude` | Claude için kurulu devbox rol dosyaları. Güncel Claude sürümünde `/agents` rol tanımlarını yönetme hakkında bilgi verir. |
| GitHub Copilot CLI | `/agent` veya `!devbox-toolkit roles --cli copilot` | `/agent` bir rol seçmek için menüyü, ikinci komut devbox rol tablosunu açar. `/agents` ve `/subagents` alt ajan ayarlarını gösterir. |

Örneğin, bitmiş bir değişikliği inceletmek için **`devbox-reviewer`** kullanılır. Diğer roller `devbox-researcher` (araştırma), `devbox-architect` (tasarım), `devbox-coder` (uygulama) ve `devbox-refactorer` (davranışı koruyarak iyileştirme). Sohbete “Son değişiklikleri devbox-reviewer ile incele” yazabilirsin. [Codex CLI](https://developers.openai.com/codex/cli/) · [Claude Code alt ajanları](https://code.claude.com/docs/en/sub-agents) · [Copilot komutları](https://docs.github.com/en/copilot/reference/copilot-cli-reference/cli-command-reference)

## Birlikte verecekleri karar

Bir müşteri siparişlerini CSV olarak indirmek istiyor. Dosyayı HTTP isteği sürerken mi üretelim, arka planda mı hazırlayalım? Tek terminal kullanacaksın. Copilot görüşmeyi yönetecek, Codex ve Claude birbirlerinin önerilerini inceleyip aynı karar metnine oy verecek. Sonuç ve gerekçeler örnek proje klasöründe kalacak.

## 1. Devbox’a gir

Zaten container içindeysen 2. adıma geç. Çalışan devbox’a **kendi bilgisayarının terminalinden** gir. İlk kez başlatıyorsan önce [kurulum adımlarını](../../README.md#quick-start) uygula.

```bash
docker exec -it ai-devbox bash
```

## 2. Container içinde kurulumu ve oturumları kontrol et

```bash
devbox-toolkit install --cli all
codex login status
claude auth status
```

Roller ve skill’ler bu kullanıcının kalıcı home dizinine kurulur. Yeni projelerde kurulum adımını atlayabilirsin. Zaten kuruluysa `No changes.` görürsün. Oturum açman gerekiyorsa Codex için `codex login --device-auth`, Claude için `claude auth login`, Copilot için `copilot login --device-code` kullan.

## 3. Örnek projeyi hazırla

**Container’daki Bash terminaline** bu bloğu yapıştır. Her deneme için ayrı bir klasör açılır. Aşağıdaki sayılar örnek veridir.

```bash
ornek=$(mktemp -d /workspace/council-siparis-XXXXXX) && cd "$ornek" && cat > olcumler.md <<'EOF'
# Sipariş dışa aktarma
- Günde yaklaşık 100 CSV isteniyor. Bunların 95'i 2 saniyede, 5'i 45 saniyede hazırlanıyor.
- HTTP geçidi 30 saniyede bağlantıyı kapatıyor.
- Uygulamanın bir arka plan işçisi var. Henüz dosya saklama veya indirme bildirimi yok.
- Kullanıcı küçük raporu hemen indirebilmeli, büyük raporu aynı isteği tekrarlamadan alabilmeli.
EOF
pwd
devbox-council list
```

Listede **`codex automatic` ve `claude automatic`** gördüğünde devam et. `copilot manual` yazabilir. Bu örnekte Copilot ana oturumdan komutları çalıştırır. Oyları Codex ve Claude verir. Bu ikisinden biri `manual` veya `unavailable` görünürse aynı satırdaki nedeni kontrol et. `automatic`, aracın otomatik katılımı desteklediğini gösterir. Oturum durumunu 2. adımdaki komutlarla görebilirsin.

Başka bir katılımcı da istiyorsan adını listeye ekle. Örneğin Codex, Claude ve OpenCode için `--participants codex,claude,opencode --max-calls 9` kullanılır. Üçünü de otomatik kullanmak için aynı proje dizininde üç satırın da `automatic` olduğunu kontrol et. Kimi Code 2.8.1 için otomatik aktarım, tanımlı model ve desteklenen API anahtarlı sağlayıcıyla çalışır. [Kimi model ve kimlik bilgisi ayarları](https://moonshotai.github.io/kimi-code/en/configuration/env-vars.html)

## 4. Copilot’u aç ve görüşmeyi başlat

Aynı klasörde **Bash terminalinden** yeni bir Copilot sohbeti aç.

```bash
copilot
```

Aşağıdaki metni **Copilot sohbetine** tek mesaj olarak yapıştır. Bu mesaj üç turda en fazla altı katılımcı çağrısına izin verir. Örnek veri ve görüşme metinleri seçilen sağlayıcılara gönderilir.

```text
agent-council skill’ini kullan. Koordinatör sen ol. Bu örnek için bir görüşme başlat.
Sipariş CSV’sini HTTP isteğinde mi, arka planda mı, yoksa rapor boyutuna göre iki yöntemle mi üretelim?
olcumler.md dosyasını oku. Soruyu, kısıtları ve başarı ölçütlerini brief.md dosyasına yaz.
devbox-council list ile katılımcıları kontrol et. Codex ve Claude’un ikisi de automatic görünüyorsa aşağıdaki komutu çalıştır.
devbox-council start --participants codex,claude --brief brief.md --evidence olcumler.md --max-calls 6
Biri otomatik katılamıyorsa sebebini göster ve dur.
İlk turda bağımsız önerilerini al. İkinci turda birbirlerinin önerilerini değerlendirmelerini iste.
Sonra tek bir karar metni hazırla ve üçüncü turda o metni ikisine de oylat.
Brief'e her katılımcının Türkçe yanıt vermesini yaz. Son mesajında Codex ve Claude için ayrı ayrı, kendi sözleriyle kısa önerilerini, çapraz değerlendirmede neyi değiştirdiklerini ve oy gerekçelerini alıntıla. Kalan itirazları ve kaynak yanıt dosyalarını göster.
Bu çalışmanın kapsamı karar vermek. Uygulamayı değiştirme.
```

Copilot terminal komutları için onay isterse gösterilen komutu kontrol edip onayla. **Bu örnekte `--manual codex` ekleme.** Bu seçenek Codex için elle yanıt beklemeyi seçer ve görüşme başladıktan sonra değiştirilemez. Üç tur boyunca `brief.md` ve `olcumler.md` dosyalarını sabit tut. Araç, oyları aynı kanıtlara bağlamak için bu dosyaları kontrol eder.

## 5. Kararı ve oyları oku

Copilot sonuç klasörünü gösterdiğinde `/exit` ile Bash’e dön. Aşağıdaki ilk komut beklerken Copilot’un verdiği **`decisions/...` yolunun tamamını** yapıştırıp Enter’a bas.

```bash
read -r -p 'Görüşme klasörü: ' gorusme
devbox-council status "$gorusme"
cat "$gorusme/decision.md"
```

`agreed`, iki katılımcının aynı metni koşulsuz kabul ettiğini gösterir. `needs_user_decision` görürsen kararı vermeden önce kalan itirazları oku. `blocked` görürsen engelin açıklaması `decision.md` içindedir. Oylama tamamlandığında aynı klasörde `codex-vote.json` ve `claude-vote.json` dosyalarından iki oyu ayrı ayrı inceleyebilirsin.

Eski bir görüşmede son oy kaydedilmişse ve tek hata geçerli JSON’un Markdown kod bloğu içinde gelmesiyse, proje klasöründe `devbox-council recheck-vote "$gorusme"` çalıştırabilirsin. Araç adayın, kanıtların ve saklanan oyun bütünlüğünü kontrol eder. Bu işlem yeni çağrı harcamaz. Sonuç `awaiting_confirmation` olursa koordinatör bütün oyların gerekçelerini okuyup kararı kesinleştirir.
