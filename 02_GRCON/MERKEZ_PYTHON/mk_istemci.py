# -*- coding: utf-8 -*-
"""GÖKTUNGU MERKEZ — dış istemci kapısı (`/istemci`).

## SORUN

Bir köprünün taşıdığı ham MAVLink akışına ve canlı kamera karelerine
bugüne kadar yalnız merkezde çalışan GCS süreci ulaşabiliyordu: veri
düzlemi (`/api/ic/akis_ac`, `/api/ic/video_ac`) yerel UDP'ye yazar ve
yalnız 127.0.0.1'den, iç anahtarla çağrılabilir. Kullanıcının kendi
bilgisayarındaki başka bir uygulama (ör. masaüstü dron/kamera paneli)
aynı köprüyü kullanamıyordu.

## ÇÖZÜM

Firma kullanıcısı, KENDİ oturum jetonuyla bu kapıya WebSocket açar ve
firmasının köprülerini kullanır:

    İstemci --WSS /istemci--> Merkez --WSS /kopru (köprünün açtığı)--> Köprü

Köprü tarafında HİÇBİR değişiklik yoktur: merkez köprüyle bugünkü
protokolü (`istek`/`yanit`, `akis`, `video_kare`) konuşur. Değişen tek
şey teslim yeridir — yerel UDP yerine istemcinin soketi.

## İSTEMCİ PROTOKOLÜ (ayırıcı alan `tur`, köprü protokolüyle aynı kalıp)

İstemci → merkez:

    {"tur":"merhaba","jeton":"<firma oturum jetonu>","istemci":"ad"}
    {"tur":"kopruler","istek_id":"1"}
    {"tur":"istek","istek_id":"2","ornek_id":7,"eylem":"seri_portlar","veri":{}}
    {"tur":"akis_ac","istek_id":"3","ornek_id":7,
     "tanim":{"tur":"seri|tcp|udp","port":"COM5","baud":57600,"host":""}}
    {"tur":"akis","kanal_id":N,"veri":"<base64 ham bayt>"}
    {"tur":"akis_kapat","istek_id":"4","kanal_id":N}
    {"tur":"video_ac","istek_id":"5","ornek_id":7,
     "kamera":{"isim":"","protokol":"rtsp","url":"rtsp://…","fps":15,"genislik":960}}
    {"tur":"video_kapat","istek_id":"6","kamera_id":N}
    {"tur":"nabiz"}

Merkez → istemci:

    {"tur":"merhaba_tamam",…} | {"tur":"hata","kod":"…","mesaj":"…"}
    {"tur":"yanit","istek_id":"…","veri":{…}} | {"tur":"yanit","istek_id":"…","hata":"…"}
    {"tur":"akis","kanal_id":N,"veri":"<base64>"}
    {"tur":"video_kare","kamera_id":N,"veri":"<base64 JPEG>"}
    {"tur":"kapandi","ne":"akis|video","kimlik":N,"neden":"…"}
    {"tur":"nabiz_tamam"}

## GÜVENLİK

- Kimlik: `/api/firma/giris` ile alınan oturum jetonu. Jeton her 120
  saniyede yeniden doğrulanır; süresi dolan ya da askıya alınan
  kullanıcının açık kanalları KAPANIR.
- Sahiplik: her istekte köprünün firmaya ait olduğu veritabanından
  doğrulanır. Başka firmanın köprüsü "bulunamadı" görünür.
- Kanal kimlikleri MERKEZ tarafından, GCS'nin kullanmadığı ayrı bir
  aralıktan verilir. İstemci kimlik SEÇEMEZ; böylece GCS'nin açık bir
  kanalını kapatamaz ve ona MAVLink yazamaz. Bir bağlantı yalnız KENDİ
  açtığı kanallara yazabilir.
- `istek` yalnız aşağıdaki SALT OKUNUR eylem listesini geçirir.
- Kanal açma/kapama `sistem_denetim` tablosuna yazılır.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import time
from typing import Any

import mk_akis as akis
import mk_video as video

# GCS kanal kimliği bağlantı kaydının `id`sidir (küçük sayılar). İstemci
# kanalları bu tabandan başlar; 32 bit işaretli tamsayıya sığar (Android
# köprüsü kimliği `Int` tutar).
KANAL_TABAN = 1_500_000_000
KAMERA_TABAN = 1_500_000_000
_KIMLIK_ARALIK = 500_000_000
_kanal_sayac = itertools.count(1)
_kamera_sayac = itertools.count(1)

BAGLANTI_BASINA_AKIS = 8
BAGLANTI_BASINA_VIDEO = 4
# Merkez genelinde eş zamanlı istemci bağlantısı ve firma başına tavan.
GENEL_ENUST_BAGLANTI = 200
FIRMA_BASINA_BAGLANTI = 16
# İstemci bu kadar paketi okumadan biriktirirse bağlantı düşürülür:
# bellek, yavaş bir istemci yüzünden sınırsız büyümemeli.
YAZMA_KUYRUK_SINIRI = 512
OTURUM_DENETIM_SN = 120.0
MERHABA_BEKLEME_SN = 15.0

# İstemcinin köprüye doğrudan sorabileceği eylemler. Hepsi salt okunur;
# durum değiştiren eylemler (servis başlat/durdur, radar, M50, ayar yaz)
# bu kapıdan GEÇMEZ.
IZINLI_EYLEMLER = frozenset({
    "sistem_bilgi", "servis_durum", "durum", "yetenekler", "dron_sayisi",
    "seri_portlar", "akis_durum",
    "video_cihazlar", "video_durum", "video_canli_durum",
})
AKIS_TURLERI = ("seri", "tcp", "udp")

_baglantilar: set = set()


# --------------------------------------------------------------------------
# Bağımlılıklar — sınavda sahte olanlarla değiştirilebilir
# --------------------------------------------------------------------------
class Baglam:
    """Veritabanı ve röle erişimi. Varsayılan uygulama gerçek modülleri
    GEÇ içe aktarır; böylece bu modül veritabanı olmadan sınanabilir."""

    def oturum_coz(self, jeton: str) -> dict | None:
        import mk_kimlik as kimlik
        return kimlik.kullanici_oturum(jeton)

    def kopruler(self, firma_id: int) -> list[dict]:
        import mk_api as api
        return api.sunucu_liste(int(firma_id))

    def ornek(self, ornek_id: int) -> dict | None:
        import mk_db as db
        return db.tek(
            "SELECT firma_id, urun, durum FROM sunucu_ornekleri "
            "WHERE ornek_id = %s", (int(ornek_id),))

    def canli(self, ornek_id: int):
        import mk_role as role
        return role.ROLE.ornek_ile(int(ornek_id))

    async def iste(self, o, eylem: str, veri: dict | None,
                   zaman_asimi: float) -> dict:
        import mk_role as role
        return await role.kopruden_iste(o, eylem, veri, zaman_asimi)

    def denetim(self, eylem: str, hedef_id: str, ayrinti: dict,
                ip: str | None) -> None:
        import mk_kimlik as kimlik
        kimlik.denetim(None, eylem, "sunucu", hedef_id, ayrinti, ip)


BAGLAM = Baglam()


def _tam(v: Any, varsayilan: int = 0) -> int:
    try:
        return int(v)
    except Exception:
        return varsayilan


def _kopru_ozet(s: dict) -> dict:
    """Köprü kaydının istemciye gösterilen alanları.

    `kurulum_uid`, `api_kodu` ve `son_ip` BİLEREK dışarıda bırakılır:
    ilk ikisi köprünün merkeze bağlanma kimliğidir ve sızarsa köprü
    taklit edilebilir.
    """
    y = s.get("yetenekler")
    if isinstance(y, str):
        try:
            y = json.loads(y)
        except Exception:
            y = {}
    return {
        "ornek_id": _tam(s.get("ornek_id")),
        "ad": str(s.get("ad") or ""),
        "aciklama": str(s.get("aciklama") or ""),
        "cevrimici": bool(s.get("cevrimici")),
        "surum": str(s.get("surum") or ""),
        "platform": str(s.get("platform") or ""),
        "makine_adi": str(s.get("makine_adi") or ""),
        "dron_sayisi": _tam(s.get("dron_sayisi")),
        "yetenekler": y if isinstance(y, dict) else {},
    }


def _tanim_temizle(t: Any) -> tuple[dict | None, str | None]:
    """Akış tanımını köprünün tanıdığı alanlara indirger."""
    if not isinstance(t, dict):
        return None, "tanim zorunlu"
    tur = str(t.get("tur") or "").lower()
    if tur not in AKIS_TURLERI:
        return None, "Desteklenmeyen bağlantı türü: %s" % (tur or "(boş)")
    temiz: dict[str, Any] = {"tur": tur}
    if tur == "seri":
        port = str(t.get("port") or "").strip()
        if not port or len(port) > 200:
            return None, "Seri port zorunlu"
        temiz["port"] = port
        temiz["baud"] = max(1200, min(4_000_000, _tam(t.get("baud"), 57600)))
    else:
        port = _tam(t.get("port"))
        if not 1 <= port <= 65535:
            return None, "Port 1-65535 olmalı"
        temiz["port"] = port
        if tur == "tcp":
            host = str(t.get("host") or "").strip()
            if not host or len(host) > 253:
                return None, "TCP için host zorunlu"
            temiz["host"] = host
    return temiz, None


def _kamera_temizle(k: Any, kid: int) -> tuple[dict | None, str | None]:
    if not isinstance(k, dict):
        return None, "kamera zorunlu"
    url = str(k.get("url") or "").strip()
    protokol = str(k.get("protokol") or "").strip().lower()
    if not protokol or len(protokol) > 32:
        return None, "Kamera protokolü zorunlu"
    if len(url) > 2000:
        return None, "Kamera adresi çok uzun"
    return {
        "id": kid,
        "isim": str(k.get("isim") or "")[:120],
        "protokol": protokol,
        "url": url,
        "fps": max(1, min(30, _tam(k.get("fps"), 15))),
        "genislik": max(160, min(3840, _tam(k.get("genislik"), 960))),
    }, None


# --------------------------------------------------------------------------
class IstemciOturumu:
    """Tek bir dış istemci bağlantısı."""

    def __init__(self, soket, ip: str | None, baglam: Baglam) -> None:
        self.soket = soket
        self.ip = ip
        self.b = baglam
        self.jeton = ""
        self.firma_id = 0
        self.kullanici_id = 0
        self.ad = ""
        # kanal_id -> ornek_id ; kamera_id -> ornek_id
        self.akislar: dict[int, int] = {}
        self.videolar: dict[int, int] = {}
        self._kuyruk = 0
        self._kare_yolda: set[int] = set()
        self._kapaniyor = False
        self._sahiplik: dict[int, tuple[float, bool]] = {}

    # -- yazma ---------------------------------------------------------
    async def yolla(self, paket: dict) -> None:
        await self.soket.send(json.dumps(paket, ensure_ascii=False,
                                         separators=(",", ":")))

    async def _yanit(self, istek_id: Any, veri: dict | None = None,
                     hata: str | None = None) -> None:
        p: dict[str, Any] = {"tur": "yanit", "istek_id": istek_id}
        if hata:
            p["hata"] = str(hata)
        else:
            p["veri"] = veri or {}
        await self.yolla(p)

    def _dusur(self, neden: str) -> None:
        if self._kapaniyor:
            return
        self._kapaniyor = True
        print("[ISTEMCI] Baglanti dusuruldu (%s, firma %s): %s"
              % (self.ad or "?", self.firma_id, neden))
        with contextlib.suppress(Exception):
            asyncio.ensure_future(self.soket.close())

    def _akis_yaz(self, kanal_id: int, v64: str) -> None:
        """Köprüden gelen MAVLink paketini istemciye yazar (ateşle-unut).

        MAVLink ATILMAZ (bir komut yanıtı kaybolabilir); bunun yerine
        okumayan istemcinin bağlantısı düşürülür.
        """
        if self._kapaniyor or not isinstance(v64, str):
            return
        if self._kuyruk >= YAZMA_KUYRUK_SINIRI:
            self._dusur("istemci veriyi okumuyor")
            return
        self._kuyruk += 1
        g = asyncio.ensure_future(self.yolla(
            {"tur": "akis", "kanal_id": kanal_id, "veri": v64}))
        g.add_done_callback(self._yazildi)

    def _yazildi(self, g) -> None:
        self._kuyruk -= 1
        with contextlib.suppress(BaseException):
            g.exception()

    def _kare_yaz(self, kamera_id: int, v64: str) -> None:
        """Canlı kareyi istemciye yazar. Önceki kare hâlâ yoldaysa yenisi
        ATILIR: gecikmiş görüntü, operatörü geçmişe bakarak karar vermeye
        iter (mk_video ile aynı ilke)."""
        if self._kapaniyor or kamera_id in self._kare_yolda:
            return
        self._kare_yolda.add(kamera_id)
        g = asyncio.ensure_future(self.yolla(
            {"tur": "video_kare", "kamera_id": kamera_id, "veri": v64}))

        def bitti(gg, k=kamera_id) -> None:
            self._kare_yolda.discard(k)
            with contextlib.suppress(BaseException):
                gg.exception()
        g.add_done_callback(bitti)

    # -- yetki ---------------------------------------------------------
    async def _oturum_gecerli(self) -> bool:
        o = await asyncio.to_thread(self.b.oturum_coz, self.jeton)
        return bool(o) and _tam(o.get("firma_id")) == self.firma_id

    async def _kopru(self, ornek_id: int):
        """Köprü bu firmaya aitse canlı oturumunu döndürür.

        `(oturum, hata)` verir. Başka firmanın köprüsü ile var olmayan
        köprü AYNI yanıtı alır; aksi halde kimlik numaraları denenerek
        hangi köprülerin var olduğu öğrenilebilirdi.
        """
        oid = _tam(ornek_id)
        if oid <= 0:
            return None, "ornek_id zorunlu"
        simdi = time.monotonic()
        onbellek = self._sahiplik.get(oid)
        if onbellek is None or simdi - onbellek[0] > 30.0:
            kayit = await asyncio.to_thread(self.b.ornek, oid)
            benim = bool(kayit) and _tam(kayit.get("firma_id")) == self.firma_id \
                and str(kayit.get("urun") or "kopru") == "kopru" \
                and str(kayit.get("durum") or "etkin") == "etkin"
            self._sahiplik[oid] = (simdi, benim)
        else:
            benim = onbellek[1]
        if not benim:
            return None, "Köprü bulunamadı"
        o = self.b.canli(oid)
        if o is None:
            return None, "Köprü çevrimiçi değil"
        return o, None

    def _denetle(self, eylem: str, ornek_id: int, ayrinti: dict) -> None:
        ayrinti = dict(ayrinti, firma_id=self.firma_id,
                       kullanici_id=self.kullanici_id, istemci=self.ad)

        def yaz() -> None:
            with contextlib.suppress(Exception):
                self.b.denetim(eylem, str(ornek_id), ayrinti, self.ip)
        with contextlib.suppress(Exception):
            asyncio.ensure_future(asyncio.to_thread(yaz))

    # -- eylemler ------------------------------------------------------
    async def kopruler(self, m: dict) -> None:
        satirlar = await asyncio.to_thread(self.b.kopruler, self.firma_id)
        liste = [_kopru_ozet(s) for s in satirlar
                 if str(s.get("urun") or "kopru") == "kopru"
                 and str(s.get("durum") or "etkin") == "etkin"]
        await self._yanit(m.get("istek_id"), {"kopruler": liste})

    async def istek(self, m: dict) -> None:
        eylem = str(m.get("eylem") or "")
        if eylem not in IZINLI_EYLEMLER:
            await self._yanit(m.get("istek_id"),
                              hata="Bu eylem istemci kapısından kullanılamaz")
            return
        o, hata = await self._kopru(m.get("ornek_id"))
        if hata:
            await self._yanit(m.get("istek_id"), hata=hata)
            return
        veri = m.get("veri") if isinstance(m.get("veri"), dict) else {}
        try:
            sonuc = await self.b.iste(o, eylem, veri, 25.0)
        except Exception as e:
            await self._yanit(m.get("istek_id"), hata=str(e) or type(e).__name__)
            return
        await self._yanit(m.get("istek_id"), sonuc)

    async def akis_ac(self, m: dict) -> None:
        iid = m.get("istek_id")
        if len(self.akislar) >= BAGLANTI_BASINA_AKIS:
            await self._yanit(iid, hata="Bu bağlantı için akış sınırı aşıldı (%d)"
                              % BAGLANTI_BASINA_AKIS)
            return
        tanim, hata = _tanim_temizle(m.get("tanim"))
        if hata:
            await self._yanit(iid, hata=hata)
            return
        o, hata = await self._kopru(m.get("ornek_id"))
        if hata:
            await self._yanit(iid, hata=hata)
            return
        oid = int(o.ornek_id)
        kid = KANAL_TABAN + next(_kanal_sayac) % _KIMLIK_ARALIK
        # Merkez ucu ÖNCE kurulur: köprü kanalı açar açmaz telemetri
        # gönderir ve teslim yeri hazır değilse ilk paketler kaybolur.
        ozet, hata = akis.AKIS.kanal_ac_istemci(
            oid, kid, tanim,
            lambda v64, k=kid: self._akis_yaz(k, v64),
            lambda _o, k: self._kanal_dustu("akis", k))
        if hata:
            await self._yanit(iid, hata=hata)
            return
        self.akislar[kid] = oid
        try:
            sonuc = await self.b.iste(o, "akis_ac",
                                      {"kanal_id": kid, "tanim": tanim}, 12.0)
            if not (sonuc or {}).get("tamam"):
                raise RuntimeError((sonuc or {}).get("hata")
                                   or "Köprü kanalı açamadı")
        except Exception as e:
            self.akislar.pop(kid, None)
            akis.AKIS.kanal_kapat(oid, kid)
            await self._yanit(iid, hata=str(e) or type(e).__name__)
            return
        if kid not in self.akislar:
            # İstek sürerken köprü ayrıldı ya da bağlantı kapandı.
            await self._yanit(iid, hata="Köprü bağlantısı koptu")
            return
        self._denetle("istemci_akis_ac", oid, {"kanal_id": kid, "tanim": tanim})
        await self._yanit(iid, {"kanal_id": kid,
                                "kanal": (sonuc or {}).get("kanal") or {}})

    async def akis_kapat(self, m: dict) -> None:
        kid = _tam(m.get("kanal_id"))
        vardi = await self._akis_birak(kid)
        if m.get("istek_id") is not None:
            await self._yanit(m.get("istek_id"), {"vardi": vardi})

    async def _akis_birak(self, kid: int) -> bool:
        oid = self.akislar.pop(kid, None)
        if oid is None:
            return False
        akis.AKIS.kanal_kapat(oid, kid)
        o = self.b.canli(oid)
        if o is not None:
            with contextlib.suppress(Exception):
                await self.b.iste(o, "akis_kapat", {"kanal_id": kid}, 8.0)
        self._denetle("istemci_akis_kapat", oid, {"kanal_id": kid})
        return True

    async def video_ac(self, m: dict) -> None:
        iid = m.get("istek_id")
        if len(self.videolar) >= BAGLANTI_BASINA_VIDEO:
            await self._yanit(iid, hata="Bu bağlantı için kamera sınırı aşıldı (%d)"
                              % BAGLANTI_BASINA_VIDEO)
            return
        kid = KAMERA_TABAN + next(_kamera_sayac) % _KIMLIK_ARALIK
        kamera, hata = _kamera_temizle(m.get("kamera"), kid)
        if hata:
            await self._yanit(iid, hata=hata)
            return
        o, hata = await self._kopru(m.get("ornek_id"))
        if hata:
            await self._yanit(iid, hata=hata)
            return
        oid = int(o.ornek_id)
        ozet, hata = video.VIDEO.kanal_ac_istemci(
            oid, kid,
            lambda v64, k=kid: self._kare_yaz(k, v64),
            lambda _o, k: self._kanal_dustu("video", k))
        if hata:
            await self._yanit(iid, hata=hata)
            return
        self.videolar[kid] = oid
        try:
            await self.b.iste(o, "video_kamera_yaz", {"kamera": kamera}, 12.0)
            sonuc = await self.b.iste(o, "video_canli_ac",
                                      {"id": kid, "fps": kamera["fps"]}, 30.0)
            if not (sonuc or {}).get("tamam"):
                raise RuntimeError((sonuc or {}).get("hata")
                                   or "Köprü canlı yayını başlatamadı")
        except Exception as e:
            await self._video_birak(kid)
            await self._yanit(iid, hata=str(e) or type(e).__name__)
            return
        if kid not in self.videolar:
            await self._yanit(iid, hata="Köprü bağlantısı koptu")
            return
        self._denetle("istemci_video_ac", oid,
                      {"kamera_id": kid, "protokol": kamera["protokol"]})
        await self._yanit(iid, {"kamera_id": kid,
                                "fps": _tam((sonuc or {}).get("fps"),
                                            kamera["fps"])})

    async def video_kapat(self, m: dict) -> None:
        kid = _tam(m.get("kamera_id"))
        vardi = await self._video_birak(kid)
        if m.get("istek_id") is not None:
            await self._yanit(m.get("istek_id"), {"vardi": vardi})

    async def _video_birak(self, kid: int) -> bool:
        oid = self.videolar.pop(kid, None)
        if oid is None:
            return False
        video.VIDEO.kanal_kapat(oid, kid)
        o = self.b.canli(oid)
        if o is not None:
            # Kayıt köprüde BIRAKILMAZ: bırakılsaydı her izleme, köprünün
            # kamera defterinde kalıcı bir satır biriktirirdi.
            for eylem in ("video_canli_kapat", "video_kamera_sil"):
                with contextlib.suppress(Exception):
                    await self.b.iste(o, eylem, {"id": kid}, 8.0)
        self._denetle("istemci_video_kapat", oid, {"kamera_id": kid})
        return True

    def _kanal_dustu(self, ne: str, kid: int) -> None:
        """Kanal istemci istemeden kapandı (köprü ayrıldı, zaman aşımı)."""
        tablo = self.akislar if ne == "akis" else self.videolar
        if tablo.pop(kid, None) is None:
            return        # kapatan biziz; bildirim gerekmez
        if self._kapaniyor:
            return
        with contextlib.suppress(Exception):
            asyncio.ensure_future(self._bildir(ne, kid))

    async def _bildir(self, ne: str, kid: int) -> None:
        with contextlib.suppress(Exception):
            await self.yolla({"tur": "kapandi", "ne": ne, "kimlik": kid,
                              "neden": "Köprü bağlantısı kapandı"})

    async def hepsini_birak(self) -> None:
        self._kapaniyor = True
        isler = [self._akis_birak(k) for k in list(self.akislar)]
        isler += [self._video_birak(k) for k in list(self.videolar)]
        if isler:
            await asyncio.gather(*isler, return_exceptions=True)


# --------------------------------------------------------------------------
def _es_adresi(soket) -> str | None:
    ip = None
    with contextlib.suppress(Exception):
        ip = soket.remote_address[0] if soket.remote_address else None
    if ip in (None, "", "127.0.0.1", "::1"):
        # Ön kapı (443) gerçek eşi X-Forwarded-For olarak yazar ve
        # istemciden gelen başlığı atar (bkz. mk_sunucu._ws_tunel).
        with contextlib.suppress(Exception):
            bas = getattr(soket, "request_headers", None)
            if bas is None:
                bas = getattr(getattr(soket, "request", None), "headers", None)
            ff = str((bas.get("X-Forwarded-For") if bas is not None else "") or "")
            ff = ff.split(",")[0].strip()
            if ff:
                ip = ff
    return ip


async def _oturum_bekcisi(o: IstemciOturumu) -> None:
    """Jetonu düzenli doğrular; geçersizse bağlantıyı düşürür."""
    while True:
        await asyncio.sleep(OTURUM_DENETIM_SN)
        try:
            gecerli = await o._oturum_gecerli()
        except Exception:
            continue      # veritabanı anlık erişilemezse kanallar düşmez
        if not gecerli:
            with contextlib.suppress(Exception):
                await o.yolla({"tur": "hata", "kod": "oturum",
                               "mesaj": "Oturum sona erdi"})
            o._dusur("oturum sona erdi")
            return


async def _eylem_yurut(o: IstemciOturumu, tur: str, m: dict) -> None:
    try:
        await getattr(o, tur)(m)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        if "ConnectionClosed" in type(e).__name__:
            return
        with contextlib.suppress(Exception):
            await o._yanit(m.get("istek_id"),
                           hata="%s: %s" % (type(e).__name__, e))


async def istemci_ws(soket, baglam: Baglam | None = None) -> None:
    """`/istemci` WebSocket bağlantısını yürütür."""
    b = baglam or BAGLAM
    o = IstemciOturumu(soket, _es_adresi(soket), b)
    bekci = None
    kayitli = False
    gorevler: set = set()
    try:
        try:
            ham = await asyncio.wait_for(soket.recv(), MERHABA_BEKLEME_SN)
            m = json.loads(ham)
        except Exception:
            return
        if not isinstance(m, dict) or m.get("tur") != "merhaba":
            await o.yolla({"tur": "hata", "kod": "merhaba",
                           "mesaj": "İlk mesaj merhaba olmalı"})
            return
        jeton = str(m.get("jeton") or "")
        oturum = await asyncio.to_thread(b.oturum_coz, jeton) if jeton else None
        if not oturum:
            # Kısa bekleme: jeton tahmini denemelerini yavaşlatır.
            await asyncio.sleep(1.0)
            await o.yolla({"tur": "hata", "kod": "oturum",
                           "mesaj": "Oturum geçersiz ya da süresi dolmuş"})
            return
        o.jeton = jeton
        o.firma_id = _tam(oturum.get("firma_id"))
        o.kullanici_id = _tam(oturum.get("kullanici_id"))
        o.ad = str(m.get("istemci") or "")[:60]
        if len(_baglantilar) >= GENEL_ENUST_BAGLANTI or sum(
                1 for x in _baglantilar if x.firma_id == o.firma_id) \
                >= FIRMA_BASINA_BAGLANTI:
            await o.yolla({"tur": "hata", "kod": "sinir",
                           "mesaj": "Eş zamanlı istemci bağlantısı sınırı aşıldı"})
            return
        _baglantilar.add(o)
        kayitli = True
        bekci = asyncio.ensure_future(_oturum_bekcisi(o))
        await o.yolla({
            "tur": "merhaba_tamam", "firma_id": o.firma_id,
            "firma": str(oturum.get("firma_kisa_ad") or ""),
            "kullanici": str(oturum.get("ad") or ""),
            "sinirlar": {"akis": BAGLANTI_BASINA_AKIS,
                         "video": BAGLANTI_BASINA_VIDEO},
            "eylemler": sorted(IZINLI_EYLEMLER),
            "akis_turleri": list(AKIS_TURLERI),
        })
        print("[ISTEMCI] Baglandi: %s (firma %s, %s)" % (o.ad or "?",
                                                       o.firma_id, o.ip))
        async for ham in soket:
            try:
                m = json.loads(ham)
            except Exception:
                continue
            if not isinstance(m, dict):
                continue
            tur = m.get("tur")
            if tur == "akis":
                # Hızlı yol: yalnız BU bağlantının açtığı kanala yazılır.
                kid = _tam(m.get("kanal_id"))
                oid = o.akislar.get(kid)
                v64 = m.get("veri")
                if oid is not None and isinstance(v64, str):
                    akis.AKIS.istemciden_geldi(oid, kid, v64)
            elif tur == "nabiz":
                await o.yolla({"tur": "nabiz_tamam"})
            elif tur in ("kopruler", "istek", "akis_ac", "akis_kapat",
                         "video_ac", "video_kapat"):
                # AYRI görev: kamera açmak 40 saniyeyi bulabilir; satır içi
                # beklenseydi o süre boyunca bu bağlantının MAVLink
                # yazıları (hızlı yol) da bekler ve komutlar gecikirdi.
                g = asyncio.ensure_future(_eylem_yurut(o, tur, m))
                gorevler.add(g)
                g.add_done_callback(gorevler.discard)
    except Exception as e:
        if "ConnectionClosed" not in type(e).__name__:
            print("[ISTEMCI] Oturum hatasi: %s: %s" % (type(e).__name__, e))
    finally:
        if bekci is not None:
            bekci.cancel()
        for g in list(gorevler):
            g.cancel()
        if gorevler:
            await asyncio.gather(*gorevler, return_exceptions=True)
        with contextlib.suppress(Exception):
            await o.hepsini_birak()
        if kayitli:
            _baglantilar.discard(o)
            print("[ISTEMCI] Ayrildi: %s (firma %s)" % (o.ad or "?", o.firma_id))


def durum() -> list[dict]:
    """Yönetim paneli için açık istemci bağlantılarının özeti."""
    return [{"firma_id": o.firma_id, "kullanici_id": o.kullanici_id,
             "istemci": o.ad, "ip": o.ip, "akis": len(o.akislar),
             "video": len(o.videolar)} for o in list(_baglantilar)]
