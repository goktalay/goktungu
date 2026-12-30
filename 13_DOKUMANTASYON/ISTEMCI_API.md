# Dış istemci kapısı (`/istemci`)

Firma kullanıcısı, kendi bilgisayarındaki başka bir uygulamadan (ör. masaüstü
dron/kamera paneli) firmasına kayıtlı köprüleri kullanabilir: köprüleri
listeler, seri portlarını sorar, bir köprü üzerinden ham MAVLink akışı açar
ve canlı kamera izler. Köprü yazılımında değişiklik gerekmez.

Kaynak: `02_GRCON/MERKEZ_PYTHON/mk_istemci.py` · Sınav: `sinav_istemci.py`

## Bağlantı

1. `POST https://goktungu.com/api/firma/giris` — gövde `{"eposta","sifre"}`.
   Yanıttaki `kullanici.jeton` 12 saat geçerlidir; saklanıp yeniden kullanılır.
2. `wss://goktungu.com/istemci` adresine WebSocket açılır; ilk mesaj:
   `{"tur":"merhaba","jeton":"…","istemci":"uygulama adı"}`.
   Yanıt `merhaba_tamam` ya da `{"tur":"hata","kod":"oturum"}`.

## Mesajlar

| İstemci → merkez | Yanıt (`tur":"yanit"`, aynı `istek_id`) |
| --- | --- |
| `kopruler` | `veri.kopruler[]`: `ornek_id, ad, cevrimici, surum, platform, makine_adi, yetenekler` |
| `istek` + `ornek_id, eylem, veri` | köprünün yanıtı; yalnız salt okunur eylemler (`seri_portlar`, `video_cihazlar`, `servis_durum`, …) |
| `akis_ac` + `ornek_id, tanim{tur: seri\|tcp\|udp, port, baud, host}` | `veri.kanal_id` |
| `akis_kapat` + `kanal_id` | `veri.vardi` |
| `video_ac` + `ornek_id, kamera{isim, protokol, url, fps, genislik}` | `veri.kamera_id, veri.fps` |
| `video_kapat` + `kamera_id` | `veri.vardi` |
| `nabiz` | `nabiz_tamam` |

Veri düzlemi (yanıt beklenmez):

- `{"tur":"akis","kanal_id":N,"veri":"<base64>"}` — iki yönde ham MAVLink baytı.
- `{"tur":"video_kare","kamera_id":N,"veri":"<base64 JPEG>"}` — merkez → istemci.
- `{"tur":"kapandi","ne":"akis|video","kimlik":N}` — köprü ayrıldı; istemci yeniden açar.

## Kurallar

- Kanal ve kamera kimliklerini merkez verir (GCS'nin kullanmadığı aralık);
  bir bağlantı yalnız kendi açtığı kanala yazabilir.
- Bağlantı başına 8 akış ve 4 kamera; köprü başına sınırlar GCS ile ortaktır
  (16 akış, 4 canlı kamera).
- Aynı seri port aynı anda hem GCS'de hem istemcide açılamaz.
- Okumayan istemcide kareler atılır; MAVLink atılmaz, bağlantı düşürülür.
- Oturum sona ererse ya da kullanıcı askıya alınırsa açık kanallar kapanır.
- Kanal açma/kapama `sistem_denetim` tablosuna yazılır.
