#!/usr/bin/env python3.11
"""Dış istemci kapısı (`/istemci`, mk_istemci) sınavı.

Veritabanı ve ağ GEREKTİRMEZ: oturum, köprü kaydı ve köprü yanıtları
sahte bir `Baglam` ile verilir; akış ve video aktarıcıları (mk_akis,
mk_video) GERÇEKTİR. Her yerde çalışır:

    python3 sinav_istemci.py
"""
import asyncio
import base64
import json
import sys

import mk_akis as akis
import mk_istemci as ist
import mk_video as video

gecti = 0
kusur = []


def olc(ad, kosul, ayrinti=""):
    global gecti
    if kosul:
        gecti += 1
    else:
        kusur.append("%s %s" % (ad, ayrinti))


class SahteSoket:
    """websockets bağlantısının bu modülün kullandığı kadarı."""
    remote_address = ("203.0.113.9", 5555)

    def __init__(self):
        self.gelen = asyncio.Queue()
        self.giden = []
        self.kapali = False
        self.tikali = None          # Event: doluyken `send` bekler

    async def recv(self):
        v = await self.gelen.get()
        if v is None:
            raise ConnectionError("ConnectionClosed")
        return v

    def __aiter__(self):
        return self

    async def __anext__(self):
        v = await self.gelen.get()
        if v is None:
            raise StopAsyncIteration
        return v

    async def send(self, metin):
        if self.tikali is not None:
            await self.tikali.wait()
        self.giden.append(json.loads(metin))

    async def close(self):
        self.kapali = True
        self.gelen.put_nowait(None)

    def yaz(self, **m):
        self.gelen.put_nowait(json.dumps(m))

    async def bekle(self, kosul, sn=3.0):
        """`kosul(paket)` doğru olan ilk giden paketi bekler."""
        son = asyncio.get_running_loop().time() + sn
        while asyncio.get_running_loop().time() < son:
            for p in self.giden:
                if kosul(p):
                    return p
            await asyncio.sleep(0.01)
        return None


class SahteKopru:
    def __init__(self, ornek_id):
        self.ornek_id = ornek_id


class SahteBaglam(ist.Baglam):
    def __init__(self):
        self.jetonlar = {"iyi": {"firma_id": 1, "kullanici_id": 11,
                                 "ad": "Deneme", "firma_kisa_ad": "F1"}}
        self.ornekler = {7: {"firma_id": 1, "urun": "kopru", "durum": "etkin"},
                         8: {"firma_id": 1, "urun": "gcs", "durum": "etkin"},
                         9: {"firma_id": 2, "urun": "kopru", "durum": "etkin"}}
        self.canlilar = {7: SahteKopru(7), 9: SahteKopru(9)}
        self.cagri = []
        self.denetimler = []
        self.akis_ac_yanit = {"tamam": True, "kanal": {"etiket": "COM5 @ 57600"}}

    def oturum_coz(self, jeton):
        return self.jetonlar.get(jeton)

    def kopruler(self, firma_id):
        return [
            {"ornek_id": 7, "ad": "Saha-1", "urun": "kopru", "durum": "etkin",
             "cevrimici": True, "kurulum_uid": "GIZLI-UID", "api_kodu": "GTK1.x",
             "son_ip": "198.51.100.1", "yetenekler": '{"dron": true}'},
            {"ornek_id": 8, "ad": "Merkezi", "urun": "gcs", "durum": "etkin"},
        ]

    def ornek(self, ornek_id):
        return self.ornekler.get(ornek_id)

    def canli(self, ornek_id):
        return self.canlilar.get(ornek_id)

    async def iste(self, o, eylem, veri, zaman_asimi):
        self.cagri.append((o.ornek_id, eylem, veri))
        if eylem == "akis_ac":
            return self.akis_ac_yanit
        if eylem == "seri_portlar":
            return {"portlar": [{"port": "COM5"}]}
        if eylem == "video_canli_ac":
            return {"tamam": True, "fps": 12}
        return {"tamam": True}

    def denetim(self, eylem, hedef_id, ayrinti, ip):
        self.denetimler.append((eylem, hedef_id, ayrinti, ip))


def b64(b):
    return base64.b64encode(b).decode("ascii")


async def baglan(b, jeton="iyi"):
    s = SahteSoket()
    g = asyncio.ensure_future(ist.istemci_ws(s, b))
    s.yaz(tur="merhaba", jeton=jeton, istemci="sinav")
    return s, g


async def sinav():
    akis.AKIS.dongu_ata(asyncio.get_running_loop())
    b = SahteBaglam()
    kopruye_giden = []
    akis.AKIS.gonderici_ata(7, lambda kid, v64: kopruye_giden.append((kid, v64)))

    # --- kimlik -----------------------------------------------------------
    s = SahteSoket()
    g = asyncio.ensure_future(ist.istemci_ws(s, b))
    s.yaz(tur="kopruler", istek_id="x")
    await g
    olc("merhaba olmadan reddedilir",
        s.giden and s.giden[0].get("kod") == "merhaba", s.giden)

    s, g = await baglan(b, "kotu")
    await g
    olc("geçersiz jeton reddedilir",
        s.giden and s.giden[0].get("kod") == "oturum", s.giden)
    olc("geçersiz jetonda köprüye hiçbir şey gitmez", b.cagri == [], b.cagri)

    # --- liste ve sorgu ---------------------------------------------------
    s, g = await baglan(b)
    m = await s.bekle(lambda p: p.get("tur") == "merhaba_tamam")
    olc("merhaba_tamam", bool(m) and m.get("firma_id") == 1, m)

    s.yaz(tur="kopruler", istek_id="1")
    y = await s.bekle(lambda p: p.get("istek_id") == "1")
    liste = (y or {}).get("veri", {}).get("kopruler", [])
    olc("yalnız köprüler listelenir", [k["ornek_id"] for k in liste] == [7], liste)
    olc("köprü kimlik bilgisi sızmaz",
        "GIZLI-UID" not in json.dumps(y) and "GTK1" not in json.dumps(y)
        and "198.51.100.1" not in json.dumps(y), y)
    olc("yetenekler sözlük olarak gelir",
        liste and liste[0]["yetenekler"] == {"dron": True}, liste)

    s.yaz(tur="istek", istek_id="2", ornek_id=7, eylem="seri_portlar", veri={})
    y = await s.bekle(lambda p: p.get("istek_id") == "2")
    olc("izinli eylem köprüye iletilir",
        (y or {}).get("veri", {}).get("portlar") == [{"port": "COM5"}], y)

    for no, eylem in (("3", "servis_durdur"), ("4", "m50_ptz"),
                      ("5", "akis_yaz"), ("6", "video_kamera_sil")):
        s.yaz(tur="istek", istek_id=no, ornek_id=7, eylem=eylem, veri={})
        y = await s.bekle(lambda p, n=no: p.get("istek_id") == n)
        olc("durum değiştiren eylem reddedilir: %s" % eylem,
            bool((y or {}).get("hata")), y)
    olc("reddedilen eylem köprüye gitmez",
        [c[1] for c in b.cagri] == ["seri_portlar"], b.cagri)

    s.yaz(tur="istek", istek_id="7", ornek_id=9, eylem="seri_portlar")
    y9 = await s.bekle(lambda p: p.get("istek_id") == "7")
    s.yaz(tur="istek", istek_id="8", ornek_id=4242, eylem="seri_portlar")
    y0 = await s.bekle(lambda p: p.get("istek_id") == "8")
    olc("başka firmanın köprüsü kullanılamaz", bool((y9 or {}).get("hata")), y9)
    olc("başka firmanın köprüsü ile olmayan köprü ayırt edilemez",
        (y9 or {}).get("hata") == (y0 or {}).get("hata"), (y9, y0))
    s.yaz(tur="akis_ac", istek_id="9", ornek_id=8,
          tanim={"tur": "tcp", "host": "127.0.0.1", "port": 5760})
    y = await s.bekle(lambda p: p.get("istek_id") == "9")
    olc("GCS kaydı köprü olarak kullanılamaz", bool((y or {}).get("hata")), y)

    # --- MAVLink akışı ----------------------------------------------------
    for no, tanim in (("10", {"tur": "dosya", "port": "/etc/passwd"}),
                      ("11", {"tur": "tcp", "port": 5760}),
                      ("12", {"tur": "udp", "port": 70000}),
                      ("13", {"tur": "seri"})):
        s.yaz(tur="akis_ac", istek_id=no, ornek_id=7, tanim=tanim)
        y = await s.bekle(lambda p, n=no: p.get("istek_id") == n)
        olc("geçersiz tanım reddedilir: %s" % json.dumps(tanim),
            bool((y or {}).get("hata")), y)
    olc("geçersiz tanımda kanal açılmaz", akis.AKIS.sayi() == 0, akis.AKIS.durum())

    s.yaz(tur="akis_ac", istek_id="20", ornek_id=7,
          tanim={"tur": "seri", "port": "COM5", "baud": 57600, "fazla": "x"})
    y = await s.bekle(lambda p: p.get("istek_id") == "20")
    kid = (y or {}).get("veri", {}).get("kanal_id", 0)
    olc("akış açılır ve kimliği merkez verir", kid >= ist.KANAL_TABAN, y)
    ac = [c for c in b.cagri if c[1] == "akis_ac"]
    olc("köprüye temizlenmiş tanım gider",
        ac and ac[-1][2] == {"kanal_id": kid, "tanim": {
            "tur": "seri", "port": "COM5", "baud": 57600}}, ac)

    akis.AKIS.kopruden_geldi(7, kid, b64(b"\xfd\x09telemetri"))
    p = await s.bekle(lambda p: p.get("tur") == "akis")
    olc("köprüden gelen bayt istemciye ulaşır",
        bool(p) and p["kanal_id"] == kid
        and base64.b64decode(p["veri"]) == b"\xfd\x09telemetri", p)

    s.yaz(tur="akis", kanal_id=kid, veri=b64(b"komut"))
    await asyncio.sleep(0.05)
    olc("istemcinin yazdığı bayt köprüye ulaşır",
        kopruye_giden == [(kid, b64(b"komut"))], kopruye_giden)

    # Başka bağlantının kanalına ve GCS kanalına yazılamaz
    s2, g2 = await baglan(b)
    await s2.bekle(lambda p: p.get("tur") == "merhaba_tamam")
    s2.yaz(tur="akis", kanal_id=kid, veri=b64(b"sizma"))
    akis.AKIS._kanallar[(7, 5)] = akis.AkisKanali(7, 5, {})     # GCS kanalı
    s.yaz(tur="akis", kanal_id=5, veri=b64(b"sizma2"))
    s2.yaz(tur="akis_kapat", istek_id="k", kanal_id=kid)
    yk = await s2.bekle(lambda p: p.get("istek_id") == "k")
    await asyncio.sleep(0.05)
    olc("başka bağlantının kanalına yazılamaz",
        len(kopruye_giden) == 1, kopruye_giden)
    olc("başka bağlantının kanalı kapatılamaz",
        (yk or {}).get("veri") == {"vardi": False}
        and akis.AKIS.kanal(7, kid) is not None, yk)
    olc("GCS kanalına istemci yazamaz (doğrudan çağrıda da)",
        akis.AKIS.istemciden_geldi(7, 5, b64(b"x")) is False)
    akis.AKIS._kanallar.pop((7, 5), None)
    await s2.close()
    await g2

    # Köprü reddederse merkez ucu sızmaz
    b.akis_ac_yanit = {"tamam": False, "hata": "COM9 açılamadı"}
    s.yaz(tur="akis_ac", istek_id="21", ornek_id=7,
          tanim={"tur": "seri", "port": "COM9"})
    y = await s.bekle(lambda p: p.get("istek_id") == "21")
    olc("köprünün hatası istemciye aktarılır",
        (y or {}).get("hata") == "COM9 açılamadı", y)
    olc("başarısız açılışta kanal sızmaz", akis.AKIS.sayi() == 1, akis.AKIS.durum())
    b.akis_ac_yanit = {"tamam": True, "kanal": {}}

    # Köprü ayrılınca istemci haber alır
    akis.AKIS.gonderici_sil(7)
    p = await s.bekle(lambda p: p.get("tur") == "kapandi" and p.get("ne") == "akis")
    olc("köprü ayrılınca kapandi bildirimi", bool(p) and p["kimlik"] == kid, p)
    olc("köprü ayrılınca kanal kalmaz", akis.AKIS.sayi() == 0)
    akis.AKIS.gonderici_ata(7, lambda k, v: kopruye_giden.append((k, v)))

    # --- kamera -----------------------------------------------------------
    s.yaz(tur="video_ac", istek_id="30", ornek_id=7,
          kamera={"isim": "Kule", "protokol": "RTSP",
                  "url": "rtsp://10.0.0.5/1", "fps": 99, "genislik": 10})
    y = await s.bekle(lambda p: p.get("istek_id") == "30")
    vid = (y or {}).get("veri", {}).get("kamera_id", 0)
    olc("kamera açılır", vid >= ist.KAMERA_TABAN and y["veri"]["fps"] == 12, y)
    yaz = [c for c in b.cagri if c[1] == "video_kamera_yaz"]
    olc("köprüye sınırlanmış kamera kaydı gider",
        yaz and yaz[-1][2]["kamera"] == {
            "id": vid, "isim": "Kule", "protokol": "rtsp",
            "url": "rtsp://10.0.0.5/1", "fps": 30, "genislik": 160}, yaz)

    jpeg = b"\xff\xd8\xff\xe0" + b"k" * 500
    video.VIDEO.kopruden_geldi(7, vid, b64(jpeg))
    p = await s.bekle(lambda p: p.get("tur") == "video_kare")
    olc("kare istemciye ulaşır",
        bool(p) and p["kamera_id"] == vid
        and base64.b64decode(p["veri"]) == jpeg, p)
    once = len([x for x in s.giden if x.get("tur") == "video_kare"])
    video.VIDEO.kopruden_geldi(7, vid, b64(b"JPEG degil"))
    await asyncio.sleep(0.05)
    olc("JPEG olmayan kare atılır",
        len([x for x in s.giden if x.get("tur") == "video_kare"]) == once)

    # Yavaş istemcide kare birikmez, MAVLink'te bağlantı düşer
    s.tikali = asyncio.Event()
    for _ in range(20):
        video.VIDEO.kopruden_geldi(7, vid, b64(jpeg))
    await asyncio.sleep(0.05)
    s.tikali.set()
    s.tikali = None
    await asyncio.sleep(0.05)
    sonra = len([x for x in s.giden if x.get("tur") == "video_kare"])
    olc("yavaş istemcide kareler biriktirilmez: 20 kareden biri gider",
        sonra == once + 1, (once, sonra))

    s.yaz(tur="video_kapat", istek_id="31", kamera_id=vid)
    y = await s.bekle(lambda p: p.get("istek_id") == "31")
    son = [c[1] for c in b.cagri][-2:]
    olc("kamera kapanınca köprüdeki yayın ve kayıt silinir",
        (y or {}).get("veri") == {"vardi": True}
        and son == ["video_canli_kapat", "video_kamera_sil"], (y, son))
    olc("kamera kanalı kalmaz", video.VIDEO.durum() == [], video.VIDEO.durum())

    # --- bağlantı kapanınca temizlik --------------------------------------
    s.yaz(tur="akis_ac", istek_id="40", ornek_id=7,
          tanim={"tur": "udp", "port": 14550})
    y = await s.bekle(lambda p: p.get("istek_id") == "40")
    kid2 = y["veri"]["kanal_id"]
    olc("her kanal ayrı kimlik alır", kid2 != kid and kid2 >= ist.KANAL_TABAN)
    await s.close()
    await g
    olc("bağlantı kapanınca kanallar kapanır", akis.AKIS.sayi() == 0)
    olc("bağlantı kapanınca köprüdeki kanal da kapatılır",
        (7, "akis_kapat", {"kanal_id": kid2}) in b.cagri, b.cagri[-3:])
    # Denetim kaydı ayrı iş parçacığında yazılır (veritabanı röle
    # döngüsünü bekletmesin); yazılması için kısa süre tanınır.
    await asyncio.sleep(0.2)
    olc("açma ve kapama denetime yazılır",
        {d[0] for d in b.denetimler} >= {
            "istemci_akis_ac", "istemci_akis_kapat",
            "istemci_video_ac", "istemci_video_kapat"}
        and all(d[2]["kullanici_id"] == 11 and d[3] == "203.0.113.9"
                for d in b.denetimler), b.denetimler)
    olc("bağlantı kaydı kalmaz", ist.durum() == [], ist.durum())

    # --- yavaş istemci: MAVLink kuyruğu sınırlıdır ------------------------
    s, g = await baglan(b)
    await s.bekle(lambda p: p.get("tur") == "merhaba_tamam")
    s.yaz(tur="akis_ac", istek_id="50", ornek_id=7,
          tanim={"tur": "udp", "port": 14551})
    y = await s.bekle(lambda p: p.get("istek_id") == "50")
    kid3 = y["veri"]["kanal_id"]
    s.tikali = asyncio.Event()
    for _ in range(ist.YAZMA_KUYRUK_SINIRI + 5):
        akis.AKIS.kopruden_geldi(7, kid3, b64(b"x" * 40))
    await asyncio.sleep(0.05)
    olc("veriyi okumayan istemci düşürülür", s.kapali)
    s.tikali.set()
    await g
    olc("düşürülen istemcinin kanalı kalmaz", akis.AKIS.sayi() == 0)

    # --- oturum sona ererse açık kanallar kapanır -------------------------
    ist.OTURUM_DENETIM_SN = 0.1
    b.jetonlar["gecici"] = dict(b.jetonlar["iyi"])
    s, g = await baglan(b, "gecici")
    await s.bekle(lambda p: p.get("tur") == "merhaba_tamam")
    s.yaz(tur="akis_ac", istek_id="60", ornek_id=7,
          tanim={"tur": "udp", "port": 14552})
    await s.bekle(lambda p: p.get("istek_id") == "60")
    olc("oturum geçerliyken bağlantı açık kalır",
        not s.kapali and akis.AKIS.sayi() == 1)
    del b.jetonlar["gecici"]
    await asyncio.wait_for(g, 3.0)
    olc("oturum bitince bağlantı ve kanallar kapanır",
        s.kapali and akis.AKIS.sayi() == 0
        and any(p.get("kod") == "oturum" for p in s.giden), s.giden[-2:])


asyncio.run(sinav())
print("gecti: %d, kusur: %d" % (gecti, len(kusur)))
for k in kusur:
    print("  KUSUR:", k)
sys.exit(1 if kusur else 0)
