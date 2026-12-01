# Putukate tuvastamine (OAK-1 + Raspberry Pi)

Minimaalne [insect-detect](https://github.com/maxsitt/insect-detect) (v2.0.0, DepthAI v3)
Luxonis OAK-1 kaamerale, koos Witty Pi 4 L3V7 akuhaldusega. Käsud:

- **`insect-stream`**: otsepilt (MJPEG stream) koos tuvastuskastidega aadressil `http://<pi>:5000/`.
- **`insect-capture`**: salvestab iga tuvastuse andmekandjale täiskaadrina ja iga putuka väljalõikena (crop) ning kirjutab selle SQLite'i andmebaasi.
- **`insect-supervisor`**: välitöö seadme põhitsükkel. Ootab, kuni SSD, lukustuv lüliti (latch), kaamera ja piisav akulaeng on olemas, juhib LED-e ja käitab tuvastust seni, kuni lüliti on sees.
- **`insect-postprocess`**: joonistab salvestatud kaadritele tuvastuskastid (overlay) ja võib pärast täiskaadrid kustutada. Käivitub iga sessiooni lõpus automaatselt, kui `processing.enabled` on `true`.

Riistvara (komponendid, viikude jaotus, toide, andmemaht, kontrollnimekiri): [HARDWARE.md](HARDWARE.md).

## Paigaldus (Raspberry Pi OS, töötab ka Linuxiga arvutis)

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
sudo apt update && sudo apt install -y swig liblgpio-dev # see on vajalik kuna need teegid puuduvad Raspberry Pi'l
uv sync --extra pi                 # arvutis: uv sync
uv run insect-download-models      # vaikimisi putukamudel (800x448 NN-arhiiv, klass "insect")

# Luba OAK-i kasutamine USB kaudu ilma root-õigusteta (ühekordselt):
echo 'SUBSYSTEM=="usb", ATTRS{idVendor}=="03e7", MODE="0666"' | sudo tee /etc/udev/rules.d/80-movidius.rules
sudo udevadm control --reload-rules && sudo udevadm trigger

# Ainult Witty Pi 4 L3V7 puhul: lülita I2C sisse (Interface Options -> I2C)
sudo raspi-config

# Ainult GPS HAT-i puhul: Interface Options -> Serial Port
#   login shell üle jadapordi: No, jadapordi riistvara: Yes
# Pi 3/4/Zero W: lisa /boot/firmware/config.txt faili rida dtoverlay=disable-bt
# (Bluetooth välja, et GPIO14/15 saaksid täisväärtusliku UART-i), siis taaskäivita
sudo usermod -aG dialout pi        # jadapordi lugemisõigus
```

## Kasutamine

```bash
uv run insect-stream                         # ava http://<pi-aadress>:5000/
uv run insect-capture -s /media/ssd/insect-data
uv run insect-capture -c configs/my.yaml -v  # oma seadistusfail, detailne logi
```

Kõik seaded on failis `configs/config.yaml`, kus igal võtmel on kommentaar. Lisaks FPS-ile, resolutsioonile, JPEG-kvaliteedile, usalduslävele, tuvastusintervallile, salvestuskohale ja GPIO viikudele on seal:

- **Fookus** (`camera.focus`):
  - `continuous`: autofookus.
  - `range`: autofookus vahemikus `range_min`–`range_max`.
  - `manual`: fikseeritud `lens_position`. Valikuline `compensation` nihutab läätse vastavalt OAK-i kiibi temperatuurile (`coeff` 0,373 sammu kraadi kohta).
- **Suum** (`camera.zoom` 1,0–3,0): digitaalne keskelt suurendamine. Salvestatud kaadrid jäävad väiksemaks, tuvastusmudel saab endiselt täie sisendresolutsiooni.
- **Säritusala** (`camera.ae_region`): automaatsäritus järgib viimati jälitatud putukat, uueneb kõige rohkem kord sekundis. Kui ühtki putukat ei jälitata, mõõdetakse säritust jälle kogu kaadri põhjal.
- **Timelapse** (`recording.timelapse_interval_s`): üks täiskaader iga N sekundi järel, ka siis, kui putukaid pole. 0 lülitab välja.
- **Väljalõiked** (`recording.crop_method`): `original` jätab kasti tuvastatud kujul, `square` laiendab selle ruuduks.
- **Sessioonijärgne töötlus** (`processing`): kastidega kaadrid (overlay) ja täiskaadrite valikuline kustutamine.
- **Aku** (`power`): Witty Pi 4 L3V7 seaded, vt allpool. Vaikimisi väljas, seega töötab kõik ka ilma Witty Pi'ta (nt võrgutoitel).
- **Süsteemi mõõdikud** (`metrics`): üks mõõtmine iga `interval_s` sekundi järel.
- **GPS** (`gps`): GPS HAT-i asukoht, vt allpool. Vaikimisi väljas.

Kaamerat saab korraga kasutada ainult üks skript.

### Failide paigutus

```
<salvestuskoht>/
  detections.db
  2026-06-01/08-30-05/                       # iga sessioon omas kaustas
    frames/<host>_<ajatempel>.jpg            # täiskaader (MJPEG otse OAK-ist)
    crops/<silt>/<host>_<ajatempel>_t<jälg>.jpg
    timelapse/<host>_<ajatempel>_timelapse.jpg
    overlays/<host>_<ajatempel>_overlay.jpg  # sessioonijärgne töötlus
```

### Andmebaas

`sessions`: `id`, `hostname`, `start_ts`, `end_ts`, `end_reason`, `session_dir`, `config_json`, `charge_start`, `charge_end` (akulaeng %), `latitude`, `longitude`, `altitude_m`, `gps_hdop`, `gps_satellites`, `gps_mode`, `gps_time` (GPS-asukoht, vt allpool)

`detections`: üks rida iga putuka kohta igas salvestatud kaadris. Veerud:
- `session_id`, `timestamp` (ISO 8601), `epoch`
- `delta_since_last_s`: sekundid sessiooni eelmisest salvestatud kaadrist. Esimese kaadri puhul NULL. Sama kaadri ridadel on sama väärtus.
- `image_path`, `crop_path`: suhtelised salvestuskoha juurkausta suhtes
- `label`, `confidence`, `track_id`
- `x_min`, `y_min`, `x_max`, `y_max`: normaliseeritud vahemikku 0–1
- `px_x_min`, `px_y_min`, `px_x_max`, `px_y_max`: pikslites
- `lens_position`, `iso`, `exposure_ms`: kaamera olek selle kaadri ajal
- `overlay_path`, `processed`, `frame_deleted`: sessioonijärgse töötluse olek

`timelapse`: `session_id`, `timestamp`, `epoch`, `image_path`, `lens_position`, `iso`, `exposure_ms`

`metrics`: üks rida iga mõõtmise kohta (`metrics.enabled`). Veerud:
- Raspberry Pi: `rpi_cpu_temp`, `rpi_cpu_usage`, `rpi_ram_used_mb`, `rpi_ram_available_mb`, `disk_free_mb`
- OAK: `oak_chip_temp`, `oak_cpu_css`, `oak_cpu_mss`, `oak_ddr_used_mb`, `oak_ddr_total_mb`
- Witty Pi: `power_input`, `charge`, `voltage_in`, `voltage_out`, `current_out`, `wittypi_temp`

Vanema versiooni andmebaasile lisatakse uued veerud avamisel automaatselt.

```bash
sqlite3 /media/ssd/insect-data/detections.db \
  "SELECT timestamp, label, confidence, track_id, delta_since_last_s, image_path FROM detections ORDER BY id DESC LIMIT 10"
```

## systemd ja signaalid

Teenusefailid (unit) on kaustas `systemd/`. Muuda enne paigaldamist neis `User`, failiteed ja SSD haakepunkt (mount).

| Signaal | Mõju |
|---|---|
| `SIGTERM` (`systemctl stop`), `SIGINT` (Ctrl+C) | korrektne peatamine, sessioon suletakse andmebaasis |
| `SIGUSR1` (`systemctl kill -s USR1 <unit>`) | logib olekurea (sündmused, tuvastused, vaba ruum) |

Väljumiskoodid (`Restart=on-failure` jaoks):

| Kood | Tähendus |
|---|---|
| 0 | peatatud |
| 2 | andmekandja pole valmis või kirjutamine ebaõnnestus |
| 3 | OAK puudub või ühendus katkes |
| 4 | OAK kuumenes üle |
| 5 | aku tühjeneb või akuplaat pole kättesaadav; teenust ei taaskäivitata |

## Supervisor (välitöö seade)

`insect-supervisor` on välitöö seadme põhiprogramm (`systemd/insect-detect-supervisor.service`):

```
tsükkel:
    kuni pole (SSD ühendatud ja LATCH_BUTTON sees ja OAK-1 ühendatud):
        SSD_LED    (GPIO16) = SSD ühendatud
        BUTTON_LED (GPIO27) = LATCH_BUTTON sees
        CAMERA_LED (GPIO18) = OAK-1 ühendatud
    käivita tuvastus       # sama mis insect-capture, eraldi lõimes (thread)
```

- **Lüliti OFF:** tuvastus peatub korrektselt, sessioon suletakse põhjusega `end_reason = latch_off`. Lüliti ON alustab uue sessiooni.
- **Tuvastus katkeb** (kaamera lahti ühendatud, SSD täis või eemaldatud, ülekuumenemine): supervisor läheb tagasi ootama ja käivitab tuvastuse uuesti, kui kõik on jälle valmis, pärast `supervisor.retry_s` sekundit.
- **Sessiooni kestus täis** (`recording.duration_min` või akulaengu põhine kestus): Pi lülitub välja, kui `power.shutdown_after_session` on `true`. Muidu tuleb enne järgmist sessiooni lüliti välja ja uuesti sisse lülitada.
- **Aku tühjeneb:** alla `power.charge_min` tuvastus ei käivitu. Järjestikused madalad näidud (nii ootamise kui salvestamise ajal) peatavad tuvastuse ja lülitavad Pi välja, kui `power.shutdown_on_low` on `true`.
- **SIGTERM:** peatab tuvastuse, kustutab LED-id ja väljub.
- **SIGUSR1:** logib hetkeoleku.

Välitöö seadmel sea `gpio.enabled: true` ja `storage.require_mount: true`. Seadega `require_mount` tähendab "SSD ühendatud", et salvestuskoht asub haagitud (mounted) kettal, kus on vähemalt `disk_min_mb` vaba ruumi.

## Aku (Witty Pi 4 L3V7)

Sea `power.enabled: true`. Plaati loetakse I2C kaudu (I2C-siin 1, aadress 0x08): aku pinge, väljundpinge ja -vool, toiteallikas (USB-C või aku) ning plaadi temperatuur. Laeng arvutatakse Li-ion elemendi pingest, 3,0 V (0 %) kuni 4,2 V (100 %), sama tabeliga mis insect-detect'is. USB-C toite korral laengut ei arvestata ja toide loetakse korras olevaks.

- **Minimaalne laeng:** alla `charge_min` (30 %) tuvastus ei käivitu ja käimasolev sessioon peatub. Sessioon peatub alles pärast `low_readings` (3) järjestikust madalat näitu, mida võetakse iga `charge_check_s` (30 s) järel, nii et üksik häire midagi ei tee. Ebaõnnestunud lugemine loetakse madalaks.
- **Väljalülitamine:** `shutdown_on_low` käivitab käsu `shutdown_cmd` (`sudo shutdown -h now`). Seejärel lülitab Witty Pi toite välja ja võib Pi oma ajakava järgi uuesti käivitada (ajakava seadistatakse Witty Pi tarkvaraga).
- **Sessiooni pikkus:** seadega `duration_by_charge` sõltub pikkus laengust alguses:

  | Laeng alguses | Pikkus |
  |---|---|
  | USB-C või ≥ 70 % | 40 min |
  | 50–69 % | 20 min |
  | 30–49 % | 10 min |

  Koos seadega `shutdown_after_session` annab see insect-detect'i tsükli "salvesta, siis lülita välja".
- **Logimine:** laeng alguses ja lõpus läheb tabelisse `sessions`, kõik näidud tabelisse `metrics`.

Teenuse kasutajal peab väljalülitamise käsu jaoks olema paroolita `sudo` (Raspberry Pi OS-i vaikimisi kasutajal `pi` on see olemas) ja ta peab kuuluma gruppi `i2c`.

## GPS (HAT jadapordil)

Sea `gps.enabled: true`. GPS-moodul (nt NEO-6M/M8N, L76X, MTK/Adafruit) on ühendatud Pi jadaporti (UART, GPIO14/15) ja saadab standardseid NMEA-lauseid; programm loeb neid otse pordist `gps.port` (`/dev/serial0`, vaikimisi 9600 baudi). gpsd-d pole vaja. Eeldatakse, et püünis sessiooni ajal ei liigu, seega salvestatakse asukoht üks kord sessiooni kohta tabelisse `sessions`:

- `latitude`, `longitude`: WGS84 kraadides
- `altitude_m`: kõrgus merepinnast (ainult 3D fix'i korral)
- `gps_hdop`: täpsuse tegur HDOP (mida väiksem, seda parem; alla 2 on hea)
- `gps_satellites`: fix'is kasutatud satelliitide arv
- `gps_mode`: 2 = 2D, 3 = 3D fix
- `gps_time`: fix'i UTC aeg moodulist

GPS ei takista kunagi tuvastust: kui jadaport puudub või fix'i pole, jääb asukoht tühjaks ja tuvastus käib edasi. Külmkäivitusel võib fix'i saamine võtta mitu minutit, seega supervisor käivitab GPS-lugemise kohe alguses ja asukoht kirjutatakse sessioonile niipea, kui fix olemas on. Seda uuendatakse ainult siis, kui asukoht nihkub rohkem kui `move_threshold_m` (50 m), HDOP väheneb vähemalt kaks korda või 2D fix muutub 3D-ks.

Kontroll Pi peal (Ctrl+C lõpetab): `cat /dev/serial0` peaks näitama `$GPGGA`/`$GNGGA` ridu.

**Viikude konfliktid.** HAT kasutab GPIO14/15. Paljudel GPS HAT-idel on ka PPS-väljund (täpse aja impulss), sageli GPIO4, mõnel GPIO18. GPIO4 võib minna konflikti Witty Pi'ga ja GPIO18 on `camera_led`. Programm PPS-i ei vaja, nii et jäta see ühendamata või vali LED-idele teised viigud (`gpio` seaded). Kontrolli oma HAT-i viikude skeemi.

```bash
sqlite3 /media/ssd/insect-data/detections.db \
  "SELECT id, start_ts, latitude, longitude, gps_hdop, gps_satellites FROM sessions ORDER BY id DESC LIMIT 5"
```

## GPIO

`insect_detect/gpio.py` pakub klassi `Board`, kus on `ssd_led` (16), `button_led` (27), `camera_led` (18) ja `latch` (19), BCM-numeratsioonis. Lülitit loetakse 50 ms debounce'iga. Vaikimisi loetakse lüliti sees olevaks, kui viik on tõmmatud kõrgeks (high); kui lüliti ühendab viigu maaga, sea `latch_pull_up: true`. Kui `gpio.enabled: false` või viikude tagaprogrammi (pin backend) pole, kasutatakse asendajat (mock).

## Testid

```bash
uv run pytest     # kaamerat pole vaja
```
