import csv
import io
import json
import math
import os
import statistics
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

API_KEY = os.environ["METEOFRANCE_API_KEY"]

BASE_OBS_URL = "https://public-api.meteofrance.fr/public/DPPaquetObs/v1/paquet/stations/horaire"
GRADIENT_C_PAR_M = 0.0065  # 0,65 °C par 100 m d'altitude
RAYON_VOISINES_KM = 80.0   # Distance max des stations voisines


def haversine_km(lat1, lon1, lat2, lon2):
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def to_float(val):
    if val is None:
        return None
    s = str(val).strip().replace(",", ".")
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def k_to_c(val):
    v = to_float(val)
    if v is None:
        return None
    return round(v - 273.15, 1) if v > 150 else round(v, 1)


def pa_to_hpa(val):
    v = to_float(val)
    if v is None:
        return None
    return round(v / 100.0, 1) if v > 2000 else round(v, 1)


def ms_to_kmh(val):
    v = to_float(val)
    return round(v * 3.6, 1) if v is not None else None


def max_consecutifs_identiques(valeurs):
    """Retourne le nombre maximal de valeurs strictement identiques d'affilée."""
    if not valeurs:
        return 0
    max_run = 1
    run = 1
    for i in range(1, len(valeurs)):
        if valeurs[i] == valeurs[i - 1]:
            run += 1
            if run > max_run:
                max_run = run
        else:
            run = 1
    return max_run


def fetch_csv(url, retries=2):
    req = urllib.request.Request(url, headers={"apikey": API_KEY, "Accept": "*/*"})
    for tentative in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=45) as resp:
                return resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", errors="ignore")[:300]
            if e.code == 429 and tentative < retries - 1:
                time.sleep(5)
                continue
            raise RuntimeError(f"HTTP {e.code} : {detail}")
        except Exception as e:
            if tentative < retries - 1:
                time.sleep(2)
                continue
            raise e


def collecter_obs_24h(heures_utc):
    """Récupère les 24 dernières heures pleines (1 appel/heure = France entière)."""
    stations = {}
    echecs_consecutifs = 0

    for dt_str in heures_utc:
        url = f"{BASE_OBS_URL}?id_departement=21&date={dt_str}&format=csv"
        try:
            texte = fetch_csv(url)
            echecs_consecutifs = 0
        except Exception as e:
            print(f"[WARN] {dt_str} : {e}", flush=True)
            echecs_consecutifs += 1
            if echecs_consecutifs >= 3 and not stations:
                print("[STOP] 3 échecs d'affilée au démarrage, arrêt rapide.", flush=True)
                return stations
            time.sleep(0.7)
            continue

        premiere_ligne = texte.splitlines()[0] if texte else ""
        delim = ";" if ";" in premiere_ligne else ","
        reader = csv.DictReader(io.StringIO(texte), delimiter=delim)

        for obs in reader:
            vtime = str(obs.get("validity_time") or "").strip()
            if not vtime:
                continue

            sid = str(obs.get("geo_id_insee") or obs.get("id_station") or "").strip()
            if not sid:
                continue

            dept = sid[:2]
            lat = to_float(obs.get("lat"))
            lon = to_float(obs.get("lon"))
            alt = to_float(obs.get("height") or obs.get("alti") or obs.get("altitude") or obs.get("alt"))

            if sid not in stations:
                stations[sid] = {
                    "id": sid,
                    "dept": dept,
                    "lat": lat,
                    "lon": lon,
                    "alt": round(alt) if alt is not None else None,
                    "heures": set(),
                    "tn": None,
                    "h_tn": "",
                    "tx": None,
                    "h_tx": "",
                    "raf_max": None,
                    "h_raf": "",
                    "pluie": 0.0,
                    "pluie_radar": None,
                    "heures_t": 0,
                    "heures_rr": 0,
                    "heures_vent": 0,
                    "vals_t": [],
                    "vals_u": [],
                    "vals_pmer": [],
                    "insolh_sum": 0.0,
                    "heures_insolh": 0,
                    "insolh_aberrant": False,
                    "ray_sum": 0.0,
                    "heures_ray": 0,
                }

            st = stations[sid]
            if st["alt"] is None and alt is not None:
                st["alt"] = round(alt)

            cle_heure = vtime[:13]
            if cle_heure in st["heures"]:
                continue
            st["heures"].add(cle_heure)
            heure = vtime[11:16]

            # Température
            t_inst = k_to_c(obs.get("t"))
            t_min = k_to_c(obs.get("tn") or obs.get("t"))
            t_max = k_to_c(obs.get("tx") or obs.get("t"))
            if t_inst is not None:
                st["vals_t"].append(t_inst)
            if t_min is not None or t_max is not None:
                st["heures_t"] += 1
            if t_min is not None and (st["tn"] is None or t_min < st["tn"]):
                st["tn"] = t_min
                st["h_tn"] = heure
            if t_max is not None and (st["tx"] is None or t_max > st["tx"]):
                st["tx"] = t_max
                st["h_tx"] = heure

            # Vent
            raf = ms_to_kmh(obs.get("fxi") or obs.get("fxy"))
            if raf is not None:
                st["heures_vent"] += 1
                if st["raf_max"] is None or raf > st["raf_max"]:
                    st["raf_max"] = raf
                    st["h_raf"] = heure

            # Pluie
            rr = to_float(obs.get("rr1"))
            if rr is not None:
                st["heures_rr"] += 1
                st["pluie"] = round(st["pluie"] + rr, 1)

            # Humidité
            u_val = to_float(obs.get("u"))
            if u_val is not None:
                st["vals_u"].append(round(u_val))

            # Pression (niveau mer)
            pmer = pa_to_hpa(obs.get("pmer"))
            if pmer is not None:
                st["vals_pmer"].append(pmer)

            # Insolation (minutes)
            insolh = to_float(obs.get("insolh"))
            if insolh is not None:
                st["heures_insolh"] += 1
                st["insolh_sum"] = round(st["insolh_sum"] + insolh, 1)
                if insolh > 60:
                    st["insolh_aberrant"] = True

            # Rayonnement global (J/cm²)
            ray = to_float(obs.get("glo") or obs.get("ray_glo01"))
            if ray is not None:
                st["heures_ray"] += 1
                st["ray_sum"] = round(st["ray_sum"] + ray, 1)

        print(f"[INFO] {dt_str} terminée ({len(stations)} stations)", flush=True)
        time.sleep(0.7)

    return stations


def temp_corrigee_altitude(t_voisine, alt_voisine, alt_station):
    """Ramène la température d'une voisine à l'altitude de la station cible."""
    if alt_voisine is None or alt_station is None:
        return t_voisine
    return t_voisine - (alt_station - alt_voisine) * GRADIENT_C_PAR_M


def detecter_anomalies(stations):
    """Compare chaque station à ses voisines (<= 80 km) et détecte les capteurs figés ou en dérive."""
    liste = list(stations.values())
    anomalies_globales = []

    for st in liste:
        st["completude"] = len(st["heures"])
        st["u_min"] = min(st["vals_u"]) if st["vals_u"] else None
        st["u_med"] = round(statistics.median(st["vals_u"]), 1) if st["vals_u"] else None
        st["pmer_med"] = round(statistics.median(st["vals_pmer"]), 1) if st["vals_pmer"] else None

    for st in liste:
        st["anomalies"] = []

        # 0. Complétude globale
        if st["completude"] < 24:
            niv = "rouge" if st["completude"] <= 18 else "orange"
            st["anomalies"].append({
                "type": "completude",
                "niveau": niv,
                "msg": f"Complétude {st['completude']}/24h",
            })

        # Capteurs figés (indépendant des voisines)
        run_t = max_consecutifs_identiques(st["vals_t"])
        if run_t >= 12:
            st["anomalies"].append({
                "type": "temp",
                "niveau": "rouge",
                "msg": f"Sonde T° figée ({run_t}h identiques à {st['vals_t'][-1]} °C)",
            })

        run_p = max_consecutifs_identiques(st["vals_pmer"])
        if run_p >= 10:
            st["anomalies"].append({
                "type": "pression",
                "niveau": "rouge" if run_p >= 16 else "orange",
                "msg": f"Pression figée ({run_p}h stables à {st['vals_pmer'][-1]} hPa)",
            })

        run_u = max_consecutifs_identiques(st["vals_u"])
        if run_u >= 18 and st["u_min"] is not None and st["u_min"] < 99:
