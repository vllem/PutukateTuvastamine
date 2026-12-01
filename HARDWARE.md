# Riistvara (välitöö karp)

Kõik, mida on vaja ühe välitöö karbi kokkupanekuks: komponendid, ühendused, toide, andmemaht, korpus ja kontrollnimekiri. Tarkvara paigaldus on failis [README.md](README.md).

> **Märge:** ⚠️-ga märgitud arvud ja väited on hinnangud või kontrollimata, mitte mõõdetud. Kontrolli need tootja dokumentatsioonist või mõõda (vt [Toite mõõtmine](#toite-mõõtmine)). Hilisem testikomplekt (benchmark) mõõdab jõudluse ja andmemahu eri kaameraseadetega.

## Komponendid

| Osa | Mudel / nõue | Milleks | Märkused |
|---|---|---|---|
| Arvuti | Raspberry Pi 4 (2 GB+) või Pi 5 | kõik programmid | ⚠️ **otsustamata.** Pi Zero 2 W (insect-detect'i valik) on 4K kaadrite dekodeerimiseks väljalõigete jaoks tõenäoliselt liiga aeglane. Pi 5 puhul kontrolli Witty Pi 4 ühilduvust. |
| Kaamera | Luxonis OAK-1 (IMX378, 12 MP) | pilt + tuvastus kaameras | USB-C kaabel Pi külge. Autofookusega versioon (fookusseaded eeldavad seda). |
| Andmekandja | SSD üle USB | kaadrid, väljalõiked, andmebaas | Pi USB 3 porti. Vt [USB toide](#usb-toide). |
| Toiteplaat | Witty Pi 4 L3V7 (UUGear) | aku, turvaline väljalülitus, RTC, ajakava | I2C aadress 0x08. Valikuline (`power.enabled`). |
| Aku | 3,7 V Li-ion element | toide väljas | Mahtuvus vastavalt [toiteeelarvele](#toiteeelarve). ⚠️ Pistik ja laadimine: vaata Witty Pi 4 L3V7 juhendit. |
| GPS | GPS HAT/moodul jadapordil (NMEA, 9600 baudi) | asukoht | nt NEO-6M/M8N, L76X, MTK. Valikuline (`gps.enabled`). |
| Lüliti | lukustuv (latching) nupp, soovitatavalt sisseehitatud LED-iga | salvestamise sisse/välja | GPIO19. Nupu LED võib olla `BUTTON_LED`. |
| LED-id | 3 tk (SSD, nupp, kaamera) + 3 takistit 220–330 Ω | olekunäit | GPIO16/17/18. |
| Korpus | ilmastikukindel karp (IP65 või parem) kaameraaknaga | kaitse | Vt [Korpus](#korpus). |
| Muu | GPIO virnastuspistik (stacking header), juhtmed, kinnitused, silikageel | | |

## Viikude jaotus (BCM / füüsiline viik)

| BCM | Füüsiline viik | Kasutaja | Suund | Seade YAML-is |
|---|---|---|---|---|
| GPIO2 (SDA) | 3 | Witty Pi I2C | – | `power.i2c_bus: 1` |
| GPIO3 (SCL) | 5 | Witty Pi I2C | – | |
| GPIO4 | 7 | ⚠️ Witty Pi (väljalülitussignaal) | – | ära kasuta |
| GPIO14 (TXD) | 8 | GPS (Pi TX → GPS RX) | välja | `gps.port: /dev/serial0` |
| GPIO15 (RXD) | 10 | GPS (GPS TX → Pi RX) | sisse | |
| GPIO16 | 36 | `SSD_LED` | välja | `gpio.ssd_led_pin` |
| GPIO17 | 11 | `BUTTON_LED` ⚠️ vt allpool | välja | `gpio.button_led_pin` |
| GPIO18 | 12 | `CAMERA_LED` | välja | `gpio.camera_led_pin` |
| GPIO19 | 35 | `LATCH_BUTTON` | sisse | `gpio.latch_button_pin` |
| 3,3 V | 1, 17 | lüliti toide | | |
| GND | 6, 9, 14, 20, 25, 30, 34, 39 | LED-ide ja moodulite maa | | |

### Võimalikud konfliktid

- ⚠️ **GPIO17:** Witty Pi 4 kasutab tõenäoliselt vaikimisi GPIO17 („system up“ signaal). See on sama viik mis `BUTTON_LED`. Kontrolli Witty Pi 4 L3V7 juhendist. Kui see nii on, vali nupu LED-ile teine vaba viik (nt GPIO27, füüsiline viik 13) ja muuda `gpio.button_led_pin`.
- ⚠️ **GPIO4:** Witty Pi kasutab seda väljalülitamiseks. Paljude GPS HAT-ide PPS-väljund (täpse aja impulss) on samuti GPIO4-l. Programm PPS-i ei vaja, nii et jäta see ühendamata.
- **GPIO18:** mõnel GPS HAT-il on PPS GPIO18-l, mis on `CAMERA_LED`. Ka siis jäta PPS ühendamata.
- **Virnastamine:** Witty Pi ja GPS HAT kasutavad mõlemad 40-viigulist pistikut. Kasuta virnastuspistikut ja kontrolli, et ükski HAT ei kasutaks samu viike, mida tabelis pole.

## Ühendused

### LED-id

Iga LED: GPIO-viik → takisti 220–330 Ω → LED-i anood (pikem jalg), katood (lühem jalg) → GND. 3,3 V juures annab see umbes 5 mA, mis on GPIO-le ohutu (alla ~16 mA viigu kohta). Ära ühenda LED-i ilma takistita.

```
GPIO16 ──[ 330 Ω ]──►|── GND    SSD_LED
GPIO17 ──[ 330 Ω ]──►|── GND    BUTTON_LED
GPIO18 ──[ 330 Ω ]──►|── GND    CAMERA_LED
```

Kui nupul on sisseehitatud LED, kontrolli selle pinget. 12 V või 5 V LED-iga nupud ei sütti 3,3 V viigult korralikult ja vajavad transistori.

### Lukustuv lüliti

Vaikimisi (`latch_pull_up: false`) loeb programm lüliti sees olevaks, kui viik on kõrge. Pi sisemine pull-down hoiab viigu madalana, kui lüliti on väljas.

```
3,3 V (viik 1) ──── lüliti ──── GPIO19 (viik 35)
```

Kui lüliti ühendab hoopis GND-ga, sea `latch_pull_up: true`. Lüliti põrget (bounce) filtreeritakse tarkvaras 50 ms.

### GPS HAT

TX/RX ristuvad: GPS TX → Pi RXD (GPIO15), GPS RX → Pi TXD (GPIO14). HAT-ina ühendub see ise. GPS-mooduli toide tavaliselt 3,3 V või 5 V, vt mooduli andmelehte. Seadistus: README, „Paigaldus“.

## Toiteeelarve

⚠️ Hinnangulised keskmised võimsused salvestamise ajal (5 V juures). Tegelikud arvud sõltuvad Pi mudelist, kaameraseadetest ja SSD-st, seega mõõda.

| Osa | Võimsus (hinnang) |
|---|---|
| Raspberry Pi 4 (koormusel) | ~3–5 W |
| Raspberry Pi 5 (koormusel) | ~5–8 W |
| OAK-1 (tuvastus käib) | ~2–3 W |
| USB SSD | ~1–3 W (kirjutamisel rohkem) |
| GPS-moodul | ~0,1–0,2 W |
| LED-id | < 0,1 W |
| **Kokku (Pi 4)** | **~6–11 W** |

Aku tööaja arvutus:

```
tööaeg (h) ≈ aku mahtuvus (Wh) × muunduri kasutegur (~0,85) / keskmine võimsus (W)
mahtuvus (Wh) = pinge (V) × mahtuvus (Ah)       nt 3,7 V × 10 Ah = 37 Wh
```

Näide: 37 Wh × 0,85 / 8 W ≈ **4 tundi**. Pikemaks tööks kasuta suuremat akut või Witty Pi ajakava (nt salvesta päeval kindlatel tundidel; seaded `power.duration_by_charge` ja `power.shutdown_after_session`).

### Toite mõõtmine

Lülita sisse `metrics.enabled: true` ja `power.enabled: true`. Tabel `metrics` salvestab Witty Pi väljundpinge ja -voolu, nii et tegelik võimsus on `voltage_out × current_out`:

```bash
sqlite3 /media/ssd/insect-data/detections.db \
  "SELECT timestamp, charge, round(voltage_out * current_out, 2) AS watts FROM metrics ORDER BY id DESC LIMIT 20"
```

### USB toide

Pi USB-pordid annavad kokku piiratud voolu (⚠️ Pi 4 puhul umbes 1,2 A kõigi portide peale). OAK-1 ja SSD koos võivad selle ületada, eriti SSD käivitumisel. Sümptomid: SSD kaob, OAK-i ühendus katkeb (väljumiskood 3), alapinge hoiatused (`vcgencmd get_throttled`). Lahendused: vähese voolutarbega SSD, toitega USB-jaotur või eraldi toide kaamerale.

## Andmemaht

⚠️ Hinnangud; täpsed arvud mõõdab hilisem testikomplekt.

| Fail | Suurus (hinnang) |
|---|---|
| 4K täiskaader, JPEG kvaliteet 80 | ~1–2 MB |
| 1080p täiskaader | ~0,3–0,6 MB |
| Väljalõige (crop) | ~10–100 KB |
| Overlay-kaader | sama kui täiskaader |
| Andmebaasi rida | < 1 KB |

Halvim juhtum: putukas on pidevalt pildis ja `detection_interval: 1.0` ning 4K kaadrid. Siis on 3600 kaadrit tunnis ≈ **4–7 GB tunnis**. Tegelikult on putukaid harvem. Mahtu vähendavad:

- suurem `recording.detection_interval`
- väiksem `camera.resolution` või `camera.jpeg_quality`
- `processing.enabled: true` + `delete_frames: true` (alles jäävad väljalõiked ja overlay'd)

Programm peatab salvestamise, kui vaba ruumi on alla `storage.disk_min_mb` (1000 MB).

## Korpus

- **Ilmastikukindlus:** IP65 või parem. Kaabliläbiviigud tihenditega.
- **Kaameraaken:** tasane klaas või akrüül otse objektiivi ees, et pilt ei moonduks. Puhasta enne paigaldust; tolm ja vihmapiisad aknal vähendavad tuvastust.
- **Kondensaat:** silikageeli kotike karpi ja/või õhutusmembraan (vent). Udune aken rikub pildi.
- **Temperatuur:** päikese käes kuumeneb karp kiiresti. Kasuta heledat korpust või varju. Pi aeglustub umbes 80–85 °C juures, OAK peatab salvestuse `oak.temp_max` (100 °C) juures. Jälgi temperatuure tabelist `metrics` (`rpi_cpu_temp`, `oak_chip_temp`).
- **Fookus ja kaugus:** vaikimisi mudel (`platform_insect-detect-tiled`) on treenitud putukatele platvormil, mida kaamera vaatab ülevalt. Platvormi kujunduse ja kauguse kohta vaata insect-detect'i dokumentatsiooni. Fikseeritud kaugusega karbis sobib `focus.mode: manual` (vaikimisi `lens_position: 156`) või `range`.
- **GPS-antenn:** vajab vaba vaadet taevasse. Plastkarp sobib, metall blokeerib. Vajadusel väline aktiivantenn (u.FL), kui moodul seda toetab.
- **Ligipääs:** lüliti ja LED-id peavad olema väljast nähtavad ja kasutatavad. SSD peab olema eemaldatav.

## Kontrollnimekiri enne välja viimist

**Seaded (`configs/config.yaml`)**

- [ ] `gpio.enabled: true`
- [ ] `storage.require_mount: true` ja õige salvestuskoht (`-s /media/ssd/insect-data` teenusefailis)
- [ ] `power.enabled: true`, kui Witty Pi on olemas
- [ ] `gps.enabled: true`, kui GPS HAT on olemas
- [ ] fookus ja kaameraseaded proovitud (`insect-stream`)

**Riistvara**

- [ ] Witty Pi ja `BUTTON_LED` viigud ei kattu (GPIO17), PPS ühendamata
- [ ] aku täis laetud
- [ ] SSD vormindatud ja haagitud (mount) samasse kohta igal käivitusel (`/etc/fstab`, `nofail`)
- [ ] karbis silikageel, aken puhas, tihendid paigas

**Proov**

- [ ] `supervisor` teenus lubatud (`systemctl enable insect-detect-supervisor`)
- [ ] kõik kolm LED-i süttivad, kui SSD, lüliti ja kaamera on olemas
- [ ] lüliti sisse → salvestamine algab, lüliti välja → peatub
- [ ] GPS fix saadakse (`sessions` tabelis `latitude` täidetud)
- [ ] Witty Pi ajakava seadistatud (kui kasutatakse)
- [ ] proovisalvestus andmebaasis olemas: `sqlite3 … "SELECT COUNT(*) FROM detections"`
