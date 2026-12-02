# Copilot sohbetinden bir özelliği tamamla

Git projesini devbox içinde aç. Roller kuruluysa aşağıdaki mesajı açık **Copilot, Codex veya Claude sohbetine** yapıştır. Örneği kendi özelliğine ve repo kurallarına göre değiştirebilirsin.

```text
Bu projede /weather uç noktası için bir test ekle. Aynı istek iki kez yapıldığında
aynı JSON gövdesinin ve HTTP 200 durumunun döndüğünü doğrulasın.

Koordinatör sen ol. Önce projeyi ve mevcut test komutunu incele. devbox-workflow
ile görev oluştur. Kabul ölçütlerini, çalışacak gerçek test komutunu ve görev
sahibinin değiştirebileceği dosyaları baştan kaydet. Testi yazması için coder
rolüne handoff ver. İzolasyon gerekiyorsa ona ayrı bir worktree hazırla.

Değişikliği ana çalışma alanında birleştir. Aynı kod üzerinde testi çalıştır ve
coder'dan bağımsız reviewer rolüne incelet. Bir bulgu çıkarsa düzeltme, yeniden
test ve inceleme adımlarını tamamla. En sonda görev kimliğini, doğrulanan kod
sürümünü, testin çıkış kodunu, kabul kanıtını ve reviewer kararını göster.
```

Bu örneği Copilot’ta başlatırsan kodlayıcı ve inceleyici olarak Copilot’un kendi alt ajanları çalışır. `devbox-workflow` görev sahipliğini, kayıtları ve tamamlama koşullarını yönetir. Sohbete “TASK-12 neden henüz tamamlanamıyor?” yazabilirsin. Terminalden bakmak istersen `devbox-workflow status` projedeki görevleri, `devbox-workflow status TASK-12` ise o görevin kanıtlarını ve bekleyen kontrollerini gösterir.

Önceden bir Council kararı alındıysa ve uygulama için izin verdiysen mesajına karar klasörünü ekle. Yalnızca modellerden görüş almak istiyorsan [karar örneğini](../copilot-council/README.md) kullan. [Kurulum ve komutlar](../../agent-toolkit/workflows/task-commands.md)
