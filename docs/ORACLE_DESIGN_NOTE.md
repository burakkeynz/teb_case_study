# 200 tablolu Oracle ortamına nasıl geçerdim?

Uygulama bugün altı tablolu bir SQLite dosyasıyla çalışıyor. Aynı işi 200 tablolu kurumsal bir Oracle veritabanında yapmam istenseydi en çok iki şeyden çekinirdim. Birincisi kullanıcının görmemesi gereken veriyi görmesi, ikincisi modelin yanlış tabloya bakıp inandırıcı ama yanlış bir sayı vermesi. Bu not bir öneridir, Oracle tarafını henüz kurmadım.

## Güvenlik ve yetki

Güvenliği bugün olduğu gibi prompt'a değil veritabanına bırakırdım. Kişisel bilgileri içermeyen view'lar (tablonun yalnız seçilen kolonlarını gösteren sanal tablolar) hazırlar ve uygulamanın hesabına yalnız bu view'lar için `READ` yetkisi verirdim [1]. Oracle'ın Data Redaction özelliği (hassas değeri sonuçta maskeleyerek gösterme) tek başına yetmez. Ekrandaki değeri gizler ama `WHERE` koşulunu kısıtlamadığı için gerçek değer deneye deneye bulunabilir [2]. Onu ancak ek bir önlem olarak kullanırdım.

Şu an uygulamayı kullanan herkes aynı veriyi görüyor. Kurumda sorguyu ortak bir hesapla değil soruyu soran kişinin kimliğiyle çalıştırırdım [3]. Kimin hangi satırları göreceğini VPD kurallarıyla (Virtual Private Database, her sorguya kullanıcıya göre otomatik satır filtresi ekler) belirler [4] ve çalışan her sorgunun denetim kaydını tutardım. Bunun bedeli hazırlığın uzaması olur. Her yeni alan için veri sahibinden onay almak gerekir ve bir kullanıcının sonucu önbellekten başkasına verilemez.

## 200 tablo arasından doğru olanı bulmak

Altı tabloda şemanın tamamını modele veriyorum. 200 tabloda bu hem pahalı olur hem de benzer adlı tablolar modeli şaşırtır. Önce her tablonun ne işe yaradığını, hangi iş terimleriyle anıldığını ve sahibini yazan bir katalog hazırlardım. Soru geldiğinde kullanıcının yetkili olduğu tablolar içinde BM25 ile arama (sorudaki kelimelerle en çok örtüşen açıklamaları öne çıkaran yöntem) yapar, bulunan tabloları birbirine bağlayan ara tabloları da yabancı anahtarlardan (iki tabloyu birbirine bağlayan kolonlar) eklerdim. Katalog güncel tutulmazsa yanlış tablo seçilir, bu yüzden her tablonun bir sorumlusu olmalı.

Bu yöntemi küçük bir deneyle sınadım. Altı gerçek tablonun yanına 194 sentetik tablo koyup 26 soruyla denedim. İlk 20 tablo ve ara tablolar alındığında gereken tabloların hepsi bulundu ve modele ortalama 23 tablo gidecekti. Embedding (metinleri anlam yakınlığına göre eşleştiren yöntem) ek bir fayda sağlamadığı için başta eklemezdim. Deney yalnız tablo seçimini ölçtü, yazılan SQL'in doğru olup olmadığını göstermez. Gerçek şemada yabancı anahtarlar eksikse sonuç daha kötü çıkabilir.

## Hesaplar ve SQL lehçesi

Ciro gibi hesapları bugün kodda denetliyorum ama 200 tablo için tek tek kural yazılamaz. Bu hesapları veri sahibinin onayladığı view'larda bir kez tanımlar, modelin de oradan okumasını isterdim. Zor tarafı birimlerin aynı tanımda anlaşması olur. Tanımı olmayan bir ölçü sorulursa sistem tahmin yürütmek yerine kullanıcıya sormalı.

SQL'i Oracle'a çevirirken otomatik araca güvenmezdim. Denediğimde SQLGlot (SQL'i çözümleyen ve çeviren Python kütüphanesi) `LIMIT`'i çevirdi ama `strftime`'ı olduğu gibi bıraktı. Oracle'ın boş metni `NULL` sayması gibi farklar da hata vermeden sonucu değiştirebilir [5]. Prompt'u, örnekleri ve denetimi Oracle'a göre yeniden yazar, referans sorguları orada tekrar doğrulardım.

## Performans, maliyet ve model

Sorguları canlı sistemde değil rapor kopyasında çalıştırırdım. Veri biraz geriden gelir ama ağır bir sorgu günlük işi yavaşlatmaz. Resource Manager (Oracle'ın sorgulara süre ve kaynak sınırı koyan aracı) ile uzun süreceği tahmin edilen sorguyu hiç başlatmaz, süreyi aşanı da keserdim [6]. Tahmin yanılırsa gerekli bir rapor da kesilebilir, sınırları buna göre ayarlamak gerekir. Bugün bir soru ortalama 0,006 $ tutuyor ve ortanca 7,9 saniye sürüyor. Bu değerler altı tablo için geçerli olduğundan yeniden ölçerdim.

Şu an soru ve şema Gemini'ye gidiyor. Gerçek kurum verisinde kurum içinde çalışan bir model veya sözleşmeli özel bir servis kullanırdım. Kurum içi model donanım ister ve doğruluğu daha düşük çıkabilir. Karar vermeden önce ikisini aynı sorularla karşılaştırırdım.

## Hangi sırayla ilerlerdim?

Önce view'ları, kullanıcı yetkilerini ve denetim kaydını kurardım. Bunlar bitmeden gerçek kişisel veriye bağlanmazdım. Sonra tek bir iş alanında 10-15 tabloyla pilot yapardım. Pilot iyi giderse tablo seçimini ekler ve sırayla diğer alanlara geçerdim.

**Kaynaklar (Oracle 19c):** [1] [GRANT](https://docs.oracle.com/en/database/oracle/oracle-database/19/sqlrf/GRANT.html), [2] [Data Redaction](https://docs.oracle.com/en/database/oracle/oracle-database/19/asoag/introduction-to-oracle-data-redaction.html), [3] [python-oracledb](https://python-oracledb.readthedocs.io/en/latest/user_guide/authentication_methods.html), [4] [VPD](https://docs.oracle.com/en/database/oracle/oracle-database/19/dbseg/using-oracle-vpd-to-control-data-access.html), [5] [NULL](https://docs.oracle.com/en/database/oracle/oracle-database/19/sqlrf/Nulls.html), [6] [Resource Manager](https://docs.oracle.com/en/database/oracle/oracle-database/19/arpls/DBMS_RESOURCE_MANAGER.html)
