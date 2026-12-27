# Kuzey Market: Türkçe Text-to-SQL Case Study

Bu proje SQL bilmeyen çalışanların e-ticaret veritabanına Türkçe soru sormasını sağlayan bir komut satırı uygulamasıdır. Soruyu SQL'e çevirir, sorguyu denetler, veritabanını değiştirmeden çalıştırır ve sonucu Türkçe açıklar.

```text
Soru : En çok iade edilen kategori hangisi?
Cevap: Kategori: Erkek Giyim; iade adedi: 150.
       Her ürün yalnız kendi kategorisinde sayıldı, üst kategoriye eklenmedi. Tarih sınırı uygulanmadı.
```

**Ölçülen doğruluk:** İlk koşuda 32 sayısal sorunun 31'i doğru (%96,9), yanlış cevap yok, biri servis hatası nedeniyle cevapsız. Ayrıntılar ve sınırları: [Değerlendirme raporu](docs/EVALUATION.md). 200 tablolu Oracle ortamı için: [Tasarım notu](docs/ORACLE_DESIGN_NOTE.md) ([PDF](docs/ORACLE_DESIGN_NOTE.pdf)).

## Kurulum

Python **3.12** gereklidir. Proje klasöründe:

```bash
python3.12 -m venv .venv
source .venv/bin/activate
pip install -e .
```

Bağımlılıkların sürümleri `pyproject.toml` içinde sabittir. macOS'ta sınandı, Linux ve Windows'ta denenmedi. (AI'a Linux ortamında kurmasını söylediğimde kendisi kurup denedi)

### API anahtarı

Uygulama Gemini API kullanır (tercihimi yaparken text-to-SQL benchmarkları inceledim ve bütçem doğrultusunda Gemini'yi tercih ettim). Anahtar yalnız `GEMINI_API_KEY` ortam değişkeninden okunur. Komut geçmişine düşmemesi için ekranda görünmeden girin: (load_env şeklinde de yapılabilirdi)

```bash
printf "Gemini anahtarı: "; read -rs GEMINI_API_KEY; echo; export GEMINI_API_KEY
```

`.env` dosyası kendiliğinden yüklenmez. [.env.example](.env.example) yalnız değişken adlarını gösterir.

### Gizli testte kullanılacak model

**`gemini-3.8-flash`**, modelin varsayılan düşünme düzeyiyle. Uygulama başka ayar yapılmadan bu modeli kullanır, ölçümler de bu ayarla yapıldı. `GEMINI_MODEL` veya `GEMINI_THINKING_LEVEL` tanımlıysa kaldırmanız tavsiye edilir.

Ölçümde soru başına ortalama maliyet yaklaşık 0,006 $ ve ortanca süre 7,9 saniyeydi. Liste fiyatı 1 Ocak 2027'de iki katına çıkıyor. Sorular sırayla işlenir. Servis yanıt vermezse bir soru iki dakikayı bulabilir.

## Kullanım

```bash
# Tek soru
python ask.py --db ecommerce_dev.db --question "Mart ayında kaç sipariş verildi?"

# Toplu çalıştırma
python ask.py --db ecommerce_dev.db --batch questions.json --out results.json
```

`questions.json`, `id` ve `question` alanları olan bir listedir. `results.json` her soru için `id`, `question`, `sql`, `rows` ve `answer` içerir. Sorgu çalışmadıysa `sql` ve `rows` null olur, nedeni `answer` alanında yazar.

| Çıkış kodu | Anlamı                                                                                                     |
| ---------: | ---------------------------------------------------------------------------------------------------------- |
|          0 | Başarılı. Toplu çalıştırmada bazı sorular hata almış olabilir. Ret ve netleştirme hata sayılmaz.           |
|          1 | Çalışma hatası veya toplu çalıştırmada bütün soruların teknik hatayla bitmesi. Sonuç dosyası yine yazılır. |
|          2 | Hatalı komut, eksik dosya veya eksik API anahtarı                                                          |

**Çıktıda iki özel durum**

- Soruda veya metin türündeki `id` alanında e-posta adresi varsa modele ve sonuç dosyasına `[e-posta gizlendi]` olarak yazılır.
- `sql` alanında `tr_key(...)` geçebilir. Bu, Türkçe harf, aksan ve boşluk farkını yok sayan bir karşılaştırma işlevidir. SQLite'ta hazır bulunmaz, uygulama kendi bağlantısında tanımlar. Aynı SQL başka bir araçta bu işlev kaydedilmeden çalışmaz (`kuzey/database/functions.py`).

## Mimari

```mermaid
flowchart TD
    Q([Türkçe soru]) --> G{Açık yazma veya<br/>e-posta isteği mi?}
    G -->|evet| R([Ret, model çağrılmaz])
    G -->|hayır| L["Gemini: SQL adayı<br/>(izinli şema, iş kuralları, sabit örnekler)"]
    L -->|SQL| V["SQL denetimi<br/>1. sözdizimi ve izin<br/>2. iş kuralı ve kişisel alan"]
    L -->|belirsiz veya yasak| C([Netleştirme veya ret])
    V -->|yasak veya istenmeyen alan| C
    V -->|uygun| X[("SQLite<br/>salt okunur, satır ve süre sınırlı")]
    V -.->|düzeltilebilir hata| L
    X -.->|düzeltilebilir hata| L
    X --> A([Satırlardan kurulan Türkçe cevap])
```

Kesikli oklar tek onarım hakkını gösterir.

1. Açık yazma ve e-posta istekleri model çağrılmadan reddedilir.
2. Model tek bir SQL adayı üretir, netleştirme sorusu sorar veya isteği reddeder.
3. SQL önce sözdizimi ve izin, sonra iş kuralları açısından denetlenir.
4. Düzeltilebilir hatada modele hatanın türü verilir ve **bir kez** yeni SQL istenir. Yeni SQL bütün denetimlerden yeniden geçer.
5. Cevabı model değil kod yazar. Dönem, iptal ve iade gibi açıklamalar yalnız sorgudan kanıtlanabiliyorsa eklenir.

| Yer                                        | Sorumluluk                                            |
| ------------------------------------------ | ----------------------------------------------------- |
| `ask.py`, `kuzey/app.py`, `kuzey/batch.py` | Komut satırı, bağımlılıklar, toplu çalıştırma         |
| `kuzey/workflow.py`                        | Akış ve onarım hakkı                                  |
| `kuzey/llm/`                               | Prompt, sabit örnekler, Gemini istemcisi              |
| `kuzey/guardrails/`                        | İzin listesi, SQL denetimi, e-posta koruması          |
| `kuzey/semantics/`                         | İş kuralı denetimi ve sorgudan kanıtlanan açıklamalar |
| `kuzey/database/`                          | Salt okunur bağlantı ve sınırlı yürütme               |
| `kuzey/response.py`                        | Türkçe cevap                                          |
| `eval/`, `tests/`                          | Ölçüm ve testler                                      |

### Hangi dosya ne yapıyor?

**Ana dosyalar**

| Dosya | Ne yapıyor? |
| --- | --- |
| [`ask.py`](ask.py) | Uygulamayı başlatan komut. Tek soru ve toplu çalıştırma buradan yapılır. |
| [`pyproject.toml`](pyproject.toml) | Python sürümü, bağımlılıklar ve kod kontrol ayarları. |
| [`.env.example`](.env.example) | Kullanılan ortam değişkenlerinin adları. |
| [`.gitignore`](.gitignore) | Repoya girmemesi gereken dosyalar. |

**`docs/` belgeler**

| Dosya | Ne yapıyor? |
| --- | --- |
| [`docs/EVALUATION.md`](docs/EVALUATION.md) | Ölçüm sonuçları, hata analizi ve sonraki adımlar. |
| [`docs/ORACLE_DESIGN_NOTE.md`](docs/ORACLE_DESIGN_NOTE.md) | 200 tablolu Oracle ortamına geçiş için tasarım notu. |
| [`docs/ORACLE_DESIGN_NOTE.pdf`](docs/ORACLE_DESIGN_NOTE.pdf) | Aynı notun PDF hali. |

**`kuzey/` uygulama**

| Dosya | Ne yapıyor? |
| --- | --- |
| [`kuzey/app.py`](kuzey/app.py) | Parçaları birbirine bağlar ve soruyu cevaplayacak akışı kurar. |
| [`kuzey/workflow.py`](kuzey/workflow.py) | Sorunun modelden cevaba kadar izlediği LangGraph akışı ve tek onarım hakkı. |
| [`kuzey/query.py`](kuzey/query.py) | SQL'i denetler, çalıştırır ve sonucu bir daha denetler. |
| [`kuzey/response.py`](kuzey/response.py) | Sorgu sonucundan Türkçe cevabı kurar. |
| [`kuzey/batch.py`](kuzey/batch.py) | Soru dosyasını okur, soruları sırayla işler ve sonuç dosyasını yazar. |
| [`kuzey/config.py`](kuzey/config.py) | Satır, süre ve boyut sınırları ile model ayarları. |
| [`kuzey/paths.py`](kuzey/paths.py) | Girdi ve çıktı dosyalarının yolunu denetler. |
| [`kuzey/models.py`](kuzey/models.py) | Modüllerin ortak kullandığı veri tipleri. |
| [`kuzey/errors.py`](kuzey/errors.py) | Hata türleri ve kullanıcıya gösterilen hata mesajları. |

**`kuzey/llm/` dil modeli**

| Dosya | Ne yapıyor? |
| --- | --- |
| [`kuzey/llm/gemini.py`](kuzey/llm/gemini.py) | Gemini'ye istek atar ve cevabını okur. |
| [`kuzey/llm/prompts.py`](kuzey/llm/prompts.py) | Modele gidecek metni hazırlar. |
| [`kuzey/llm/examples.py`](kuzey/llm/examples.py) | Prompt'a eklenen sabit örnekler. |
| [`kuzey/llm/reply.py`](kuzey/llm/reply.py) | Modelden beklenen cevabın biçimi. |

**`kuzey/guardrails/` güvenlik**

| Dosya | Ne yapıyor? |
| --- | --- |
| [`kuzey/guardrails/policy.py`](kuzey/guardrails/policy.py) | Okunabilecek tablo, kolon ve işlevlerin listesi. |
| [`kuzey/guardrails/request.py`](kuzey/guardrails/request.py) | Açık yazma ve e-posta isteklerini modele gitmeden yakalar. |
| [`kuzey/guardrails/sql_validator.py`](kuzey/guardrails/sql_validator.py) | SQL'i çalıştırmadan önce sözdizimi ve izin açısından denetler. |
| [`kuzey/guardrails/privacy.py`](kuzey/guardrails/privacy.py) | E-posta adreslerini maskeler ve cevaba çıkmasını engeller. |

**`kuzey/database/` veritabanı**

| Dosya | Ne yapıyor? |
| --- | --- |
| [`kuzey/database/connection.py`](kuzey/database/connection.py) | Veritabanını salt okunur açar ve e-postasız view'ları kurar. |
| [`kuzey/database/authorizer.py`](kuzey/database/authorizer.py) | SQLite'ın her okuma isteğini izin listesine göre onaylar veya reddeder. |
| [`kuzey/database/executor.py`](kuzey/database/executor.py) | Sorguyu satır, süre ve boyut sınırı içinde çalıştırır. |
| [`kuzey/database/catalog.py`](kuzey/database/catalog.py) | Verilen dosyada beklenen tablo ve kolonların bulunduğunu kontrol eder. |
| [`kuzey/database/functions.py`](kuzey/database/functions.py) | Türkçe karakter farkını yok sayan `tr_key` işlevi. |

**`kuzey/semantics/` iş kuralları**

| Dosya | Ne yapıyor? |
| --- | --- |
| [`kuzey/semantics/rules.py`](kuzey/semantics/rules.py) | Modele anlatılan şema ve iş kuralları. |
| [`kuzey/semantics/known_values.py`](kuzey/semantics/known_values.py) | Kategori, sipariş durumu gibi değerlerin veritabanından okunan kısa sözlüğü. |
| [`kuzey/semantics/checks.py`](kuzey/semantics/checks.py) | İş kuralı denetimlerini sırayla çalıştırır ve sonucu toplar. |
| [`kuzey/semantics/revenue.py`](kuzey/semantics/revenue.py) | Ciro, net ciro ve ortalama sepet hesabını denetler. |
| [`kuzey/semantics/period.py`](kuzey/semantics/period.py) | Sorulan dönem ile sorgunun tarih aralığını karşılaştırır. |
| [`kuzey/semantics/coverage.py`](kuzey/semantics/coverage.py) | İstenen sipariş durumlarını, müşteri hesaplarını ve müşteri alanlarını denetler. |
| [`kuzey/semantics/metric.py`](kuzey/semantics/metric.py) | Sorulan ölçü ile hesaplanan ölçünün aynı olup olmadığına bakar. |
| [`kuzey/semantics/wording.py`](kuzey/semantics/wording.py) | "İptaller dahil" gibi açık istisna isteklerini tanır. |
| [`kuzey/semantics/lineage.py`](kuzey/semantics/lineage.py) | Bir kolonun hangi tablodan geldiğini alt sorgular boyunca izler. |
| [`kuzey/semantics/filters.py`](kuzey/semantics/filters.py) | Bir koşulun hangi değerleri elediğini bulur. |
| [`kuzey/semantics/facts.py`](kuzey/semantics/facts.py) | Cevapta söylenebilecek, sorgudan kanıtlanan bilgileri çıkarır. |
| [`kuzey/semantics/outputs.py`](kuzey/semantics/outputs.py) | Sonuç kolonlarına Türkçe ad ve birim verir. |
| [`kuzey/semantics/review.py`](kuzey/semantics/review.py) | Denetim sonucunun veri tipleri. |

**`eval/` ölçüm**

| Dosya | Ne yapıyor? |
| --- | --- |
| [`eval/run.py`](eval/run.py) | Soruları gerçek modelle çalıştırır ve cevapları kaydeder. |
| [`eval/score.py`](eval/score.py) | Kayıtlı cevapları puanlar ve rapor üretir. |
| [`eval/references.py`](eval/references.py) | Referans SQL'ler. Uygulama bu dosyayı görmez. |
| [`eval/compare.py`](eval/compare.py) | Cevap satırlarını referans satırlarla karşılaştırır. |
| [`eval/records.py`](eval/records.py) | Koşu kayıtlarını yazar ve okur. |
| [`eval/pricing.py`](eval/pricing.py) | Token sayısından maliyeti hesaplar. |
| [`eval/freeze.py`](eval/freeze.py) | Soruları ve referansları ölçümden önce dondurur. |
| [`eval/frozen.json`](eval/frozen.json) | Dondurulan dosyaların özetleri. |
| [`eval/questions_main.json`](eval/questions_main.json) | Geliştirmede de kullanılan sorular. |
| [`eval/questions_holdout.json`](eval/questions_holdout.json) | Ölçümden önce ayrıca yazılan yeni sorular. |

<details>
<summary>Test dosyaları</summary>

**`tests/` ortak dosyalar**

| Dosya | Ne yapıyor? |
| --- | --- |
| [`tests/support.py`](tests/support.py) | Testlerin ortak hazırlık işlevleri. |
| [`tests/fixtures/market.sql`](tests/fixtures/market.sql) | Testlerde kullanılan küçük sentetik veritabanı. |

**`tests/integration/` parçalar birlikte**

| Dosya | Ne yapıyor? |
| --- | --- |
| [`tests/integration/test_cli.py`](tests/integration/test_cli.py) | Komut satırını baştan sona dener. |
| [`tests/integration/test_database.py`](tests/integration/test_database.py) | Salt okuma, izin ve kaynak sınırları. |
| [`tests/integration/test_query.py`](tests/integration/test_query.py) | SQL denetimi ile çalıştırmanın birlikte işlemesi. |
| [`tests/integration/test_generation.py`](tests/integration/test_generation.py) | Model cevabından veritabanı sonucuna kadar olan yol. |
| [`tests/integration/test_workflow.py`](tests/integration/test_workflow.py) | Akış, onarım, gizlilik ve müşteri alanları. |
| [`tests/integration/test_known_values.py`](tests/integration/test_known_values.py) | Değer sözlüğünün okunması. |
| [`tests/integration/test_semantic_equivalence.py`](tests/integration/test_semantic_equivalence.py) | İş kuralı kararının gerçek sonuçla uyuşması. |
| [`tests/integration/test_evaluation.py`](tests/integration/test_evaluation.py) | Ölçüm aracı. |

**`tests/unit/` tek tek modüller**

| Dosya | Ne yapıyor? |
| --- | --- |
| [`tests/unit/test_architecture.py`](tests/unit/test_architecture.py) | Uygulamanın test ve ölçüm koduna bağlanmadığını denetler. |
| [`tests/unit/test_batch.py`](tests/unit/test_batch.py) | Toplu çalıştırma ve sonuç dosyası. |
| [`tests/unit/test_config.py`](tests/unit/test_config.py) | Sınırlar ve model ayarları. |
| [`tests/unit/test_paths.py`](tests/unit/test_paths.py) | Dosya yolu denetimleri. |
| [`tests/unit/test_models.py`](tests/unit/test_models.py) | Ortak veri tipleri. |
| [`tests/unit/test_functions.py`](tests/unit/test_functions.py) | `tr_key` işlevi. |
| [`tests/unit/test_gemini.py`](tests/unit/test_gemini.py) | Gemini istemcisi, sahte bağlantıyla. |
| [`tests/unit/test_prompts.py`](tests/unit/test_prompts.py) | Prompt metni. |
| [`tests/unit/test_reply.py`](tests/unit/test_reply.py) | Model cevabının biçimi. |
| [`tests/unit/test_request.py`](tests/unit/test_request.py) | Yazma ve e-posta isteklerinin tanınması. |
| [`tests/unit/test_privacy.py`](tests/unit/test_privacy.py) | E-posta maskeleme. |
| [`tests/unit/test_sql_validator.py`](tests/unit/test_sql_validator.py) | SQL güvenlik denetimi. |
| [`tests/unit/test_semantic_checks.py`](tests/unit/test_semantic_checks.py) | Her iş kuralı için doğru ve yanlış sorgular. |
| [`tests/unit/test_review.py`](tests/unit/test_review.py) | İstisnalar ve sorgudan kanıtlanan bilgiler. |
| [`tests/unit/test_coverage.py`](tests/unit/test_coverage.py) | Sipariş durumu ve müşteri kapsamı. |
| [`tests/unit/test_metric.py`](tests/unit/test_metric.py) | Sorulan ölçü ile hesabın uyuşması. |
| [`tests/unit/test_period.py`](tests/unit/test_period.py) | Dönem denetimi. |
| [`tests/unit/test_wording.py`](tests/unit/test_wording.py) | İstisna sözlerinin tanınması. |
| [`tests/unit/test_response.py`](tests/unit/test_response.py) | Türkçe cevap metni. |
| [`tests/unit/test_eval_metrics.py`](tests/unit/test_eval_metrics.py) | Karşılaştırma, oran ve maliyet hesapları. |

</details>

`__init__.py` dosyaları yalnız klasörleri Python paketi yapar.

## Teknoloji seçimleri

| Seçim                       | Neden                                                                    | Bedeli                                                                                                   |
| --------------------------- | ------------------------------------------------------------------------ | -------------------------------------------------------------------------------------------------------- |
| **Gemini 3.8 Flash**        | Yapılandırılmış çıktı, düşük maliyet, ölçülen sorularda yeterli doğruluk | Şema ve soru dışarıya gider. Servis hatalarına bağımlılık. Başka modelle karşılaştırılmadı.              |
| **Şemanın tamamını vermek** | Altı tablo prompt'a sığar, gerekli tablo atlanamaz                       | 200 tabloya bu haliyle ölçeklenmez                                                                       |
| **Sabit örnekler**          | Öngörülebilir ve kolay sınanır                                           | Soruya göre uyarlanmaz                                                                                   |
| **LangGraph**               | Dallanma ve onarım döngüsü açıkça görünür                                | Bu boyuttaki akış düz Python ile de yazılabilirdi. Ek paketler ve yaklaşık 1,6 sn açılış süresi getirir. |
| **SQLGlot**                 | SQL'i çalıştırmadan önce yapısından denetler                             | Tanımadığı yazımı reddeder                                                                               |
| **Cevabı kodla kurmak**     | Rakam uydurulamaz, sonuç satırları modele gitmez                         | Cümleler model kadar akıcı değildir                                                                      |
| **Tek onarım hakkı**        | Süre ve maliyet sınırlı kalır                                            | İkinci denemede de hatalıysa cevap verilmez                                                              |

## İş kuralları ve varsayımlar

Case'teki yedi kural uygulanır: ciro iptaller hariç ve kargosuz hesaplanır, net ciroda iadeler düşülür, sipariş tarihleri Türkiye saatine göredir, müşteri sayısına silinmiş hesaplar girmez, satıştaki ürünler aktif olanlardır, e-posta gösterilmez ve veritabanı değişmez. Kullanıcı açıkça farklı bir hesap isterse ("iptaller dahil") yalnız ilgili kural esner.

Case'in açık bıraktığı noktalarda yapılan varsayımlar:

- **Yıl:** Soruda yıl yoksa ve veri tek yıla aitse o yıl kullanılır. Veri birden çok yılı kapsıyorsa hangi yıl olduğu sorulur.
- **"Geçen ay":** Bugüne göre değil, verideki son sipariş gününe göre hesaplanır.
- **Net ciro:** Dönem sorularında iade, iade edildiği güne yazılır. "Bu siparişlerden kalan" denirse siparişin dönemine yazılır.
- **Sipariş sayısı:** İptaller dahildir, çünkü sipariş verilmiştir. "İptaller hariç" denirse çıkarılır.
- **Ortalama sepet:** Ciro bölü iptal edilmemiş sipariş sayısıdır.
- **Ana kategori:** Bütün alt kategorileri kapsar.
- **"En çok iade edilen":** Adet veya tutar olabilir. Kullanılan ölçü cevapta yazar.

Sonucu değiştiren varsayımlar cevaba eklenir. Uygulama bir noktayı sorgudan kanıtlayamazsa bunu "doğrulanamadı" diye belirtir.

## Güvenlik

Koruma prompt'a bırakılmaz, her katman bağımsız çalışır:

- **Salt okuma:** Dosya `mode=ro` ile açılır ve `query_only` etkindir. SQLite authorizer'ı okuma dışındaki her işlemi reddeder.
- **İzin listesi:** Yalnız tanımlı tablo, kolon ve işlevler kullanılabilir. SQL çalışmadan önce yapısı denetlenir, SQLite da çalıştırırken aynı listeyi uygular.
- **E-posta:** Sorguların gördüğü tablolarda e-posta kolonu yoktur. Çıktı ayrıca e-posta adresi için taranır.
- **Müşteri bilgisi:** İsimler gösterilebilir. Şehir, kayıt tarihi ve hesap durumu yalnız soru istiyorsa gösterilir. İstenmediyse sorgu çalışmaz ve hangi alanların istendiği sorulur.
- **Kaynak sınırı:** En çok 1.000 satır ve 5 saniye. Sonuç kesilirse cevap bunu söyler.
- **Modele giden veri:** Soru, izinli şema, iş kuralları ve kısa bir değer sözlüğü (kategori, sipariş durumu, iade nedeni, kupon kodu, ilk ve son sipariş günü). Müşteri kaydı, ürün açıklaması ve sorgu sonucu gitmez.

Google'ın [koşullarına göre](https://ai.google.dev/gemini-api/terms) ücretsiz kotada gönderilen içerik ürün geliştirmede kullanılabilir. Gerçek şirket verisinde ücretli katman veya kurumsal sözleşme gerekir.

<details>
<summary>Ayarlanabilir sınırlar</summary>

| Değişken                       | Varsayılan | Anlamı                                                                                 |
| ------------------------------ | ---------: | -------------------------------------------------------------------------------------- |
| `KUZEY_MAX_ROWS`               |       1000 | Satır sayısı                                                                           |
| `KUZEY_TIMEOUT_SECONDS`        |          5 | Sorgu süresi                                                                           |
| `KUZEY_LOCK_TIMEOUT_SECONDS`   |          1 | Kilitli dosyayı bekleme                                                                |
| `KUZEY_MAX_VALUE_BYTES`        |      65536 | Tek değerin boyutu                                                                     |
| `KUZEY_MAX_RESULT_BYTES`       |    1048576 | Sonucun toplam boyutu                                                                  |
| `KUZEY_MAX_SQL_BYTES`          |      32768 | SQL metni                                                                              |
| `KUZEY_MAX_LIKE_PATTERN_BYTES` |       1000 | LIKE deseni                                                                            |
| `KUZEY_LOG_LEVEL`              |     kapalı | `INFO` ise süre, token ve onarım sayısı stderr'e yazılır. Soru, SQL ve sonuç yazılmaz. |

`HTTPS_PROXY` ve `ALL_PROXY` ayarlarına uyulur. Adres SOCKS ise `pip install -e ".[socks]"` gerekir.

</details>

## Test ve değerlendirme

Testler API anahtarı ve ağ istemez. Sahte model cevapları kullanır, yani **modelin doğruluğunu göstermez**.

```bash
python -m unittest discover -s tests -t .
```

Doğruluk ayrı bir araçla, gerçek modelle ölçülür. İlk komut **ücretli** çağrı yapar, `--live` yazılmazsa yalnız maliyet tahmini gösterir.

```bash
python -m eval.run --db ecommerce_dev.db --set main --official sample_questions.json --out runs/main --live
python -m eval.score --run runs/main --db ecommerce_dev.db --second-sql tests/fixtures/market.sql
```

Yöntem, hata analizi ve sonraki adımlar [değerlendirme raporundadır](docs/EVALUATION.md).

## Bilinen eksikler

- **Ölçüm küçüktür.** Her soru bir kez soruldu, sayısal soruların çoğu geliştirmede de kullanıldı. Modelin değişkenliği bilinmiyor.
- **Bazı mantık hataları yakalanmaz.** Elle bozulmuş 14 sorgunun 6'sı iş kuralı denetiminden geçti: indirimin adetle çarpılması, pasif ürünlerin satışta sayılması, alt kategorilerin atlanması, ters sıralama, ciroda yalnız aktif müşteriler ve farklı yazılmış şehir adı. Bunlarda yalnız prompt'taki kurallara güvenilir.
- **Onarım gerçek modelle görülmedi.** Ölçümde ilk SQL'lerin hepsi geçerliydi. Onarım yalnız sahte modelle sınandı.
- **Servis hataları.** Bir soru HTTP 504 nedeniyle cevapsız kaldı. Sonraki tek denemede doğru yanıtlandı, ama sorunun tekrarlamayacağı gösterilmedi. En kötü durumda bir soru yaklaşık 170 saniye sürebilir.
- **Dolaylı prompt injection.** Kupon kodu gibi sözlük değerleri modele gider ve içine talimat yazılabilir. Yazma ve e-posta yine engellenir, ama model yanlış bir sorguya yönelebilir.
- **Tablo okumayan sorgu.** Model `SELECT 'metin'` gibi bir sorgu yazarsa bu metin sonuç gibi gösterilebilir.
- **Müşteri alanı denetimi kelimelere bakar.** "Memleket" gibi tanımadığı bir sözde gereksiz netleştirme sorabilir. "Tarih" sözü başka bir amaçla geçerse kayıt tarihini gösterebilir.
- **Kullanıcı yetkisi yoktur.** Herkes aynı verileri görür.

Bonuslardan soru başına süre ve maliyet ölçümü ile testler yapıldı. Soruya göre tablo seçimi yalnız ayrı bir deneyde incelendi. Soruya göre örnek seçimi ve web arayüzü yapılmadı.

## Yapay zekâ kullanımı

Bu çalışmada yapay zeka araçlarından yararlandım. Bu README'nin taslağını da Claude Code ile hazırladım, sonra kendim düzenledim.

- **Claude Code:** Uygulama kodunun, testlerin ve belgelerin yazılması, ölçüm ve doğrulama betiklerinin çalıştırılması kısmında Claude Code'a ilgili promptları bizzat kendim verdim, çıktısını ve benchmarkları okumakla birlikte gereksiz yapmış olduğu kodları olabildiğince refactor ederken kullandım.
- **ChatGPT:** Kendi düşündüğüm mimarilerle birlikte sektörde text-to-SQL yaklaşımlarında neler olduğunu öğrenmek adına web_search yaparken, bulduğum makaleleri özetlerken ve mimari alternatiflerin araştırılması kısmında ChatGPT'den yararlandım.

Davranış sorularını Claude puanladı. Bağımsız kod incelemelerinde ve iki refactoring yamasında ChatGPT ve Codex'ten yararlandım.

Uygulama çalışırken yalnız Gemini API kullanılır.

## Yerel model kullanmak isterseniz

Uygulama şu an yalnız Gemini ile çalışır. Dilerseniz Ollama gibi yerel bir model de bağlayabilirsiniz ama bunun için küçük bir kod eklemesi gerekir. `kuzey/llm/gemini.py` içindeki `generate` ile aynı girdiyi alıp aynı çıktıyı veren bir istemci yazmanız ve `kuzey/app.py` içinde Gemini yerine onu kullanmanız yeterli. Denetimler, iş kuralları ve cevap üretimi aynı kalır. Yerel modelle deneme yapmadığım için doğruluğu ayrıca ölçmeniz gerekir.
