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
from zoneinfo import ZoneInfo

TZ_PARIS = ZoneInfo("Europe/Paris")


def utc_vers_paris(dt_str):
    dt = datetime.fromisoformat(dt_str.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(TZ_PARIS)


API_KEY = os.environ["METEOFRANCE_API_KEY"]

BASE_OBS_URL = "https://public-api.meteofrance.fr/public/DPPaquetObs/v2/paquet/stations/horaire"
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
    if not s or s.upper() in ("NA", "NAN"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def get_col(obs, *noms):
    """Récupère la première valeur non vide parmi plusieurs noms de colonnes (insensible à la casse)."""
    for nom in noms:
        val = obs.get(nom)
        if val is not None and str(val).strip() != "":
            return val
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
            if e.code in (401, 403):
                raise RuntimeError(
                    f"HTTP {e.code} : clé API refusée sur DPPaquetObs/v2 "
                    f"(vérifie le secret GitHub METEOFRANCE_API_KEY avec la clé v2 d'index.html) — {detail}"
                )
            raise RuntimeError(f"HTTP {e.code} : {detail}")
        except Exception as e:
            if tentative < retries - 1:
                time.sleep(2)
                continue
            raise e


def collecter_obs_24h(heures_utc):
    """Récupère les 24 dernières heures pleines via API v2 (1 appel/heure = France entière)."""
    stations = {}
    heures_reussies = []
    echecs_consecutifs = 0
    colonnes_loggees = False

    for dt_str in heures_utc:
        url = f"{BASE_OBS_URL}?date={dt_str}&format=csv"
        try:
            texte = fetch_csv(url)
            echecs_consecutifs = 0
            heures_reussies.append(dt_str)
        except Exception as e:
            print(f"[WARN] {dt_str} : {e}", flush=True)
            echecs_consecutifs += 1
            if echecs_consecutifs >= 3 and not stations:
                print("[STOP] 3 échecs d'affilée au démarrage, arrêt rapide.", flush=True)
                return stations, heures_reussies
            time.sleep(0.7)
            continue

        premiere_ligne = texte.splitlines()[0] if texte else ""
        delim = ";" if ";" in premiere_ligne else ","
        reader = csv.DictReader(io.StringIO(texte), delimiter=delim)

        if not colonnes_loggees and reader.fieldnames:
            colonnes_loggees = True
            print(f"[INFO] Colonnes CSV v2 ({len(reader.fieldnames)}) : {list(reader.fieldnames)}", flush=True)

        for raw_obs in reader:
            obs = {(k.strip().lower() if k else ""): v for k, v in raw_obs.items()}
            vtime = str(get_col(obs, "validity_time", "date") or "").strip()
            if not vtime:
                continue

            sid = str(get_col(obs, "geo_id_insee", "id_station", "num_poste") or "").strip()
            if not sid:
                continue

            dept = sid[:2]
            lat = to_float(get_col(obs, "lat", "latitude"))
            lon = to_float(get_col(obs, "lon", "longitude"))
            alt = to_float(get_col(obs, "height", "alti", "altitude", "alt", "elevation", "z"))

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
                    "vent_moy_max": None,
                    "h_vent_moy": "",
                    "raf_max": None,
                    "h_raf": "",
                    "pluie": 0.0,
                    "pluie_radar": None,
                    "heures_t": 0,
                    "heures_td": 0,
                    "heures_rr": 0,
                    "heures_vent": 0,
                    "heures_dd": 0,
                    "heures_t10": 0,
                    "heures_t20": 0,
                    "heures_t50": 0,
                    "heures_t100": 0,
                    "heures_neige": 0,
                    "vals_t": [],
                    "vals_u": [],
                    "vals_pmer": [],
                    "insolh_sum": 0.0,
                    "heures_insolh": 0,
                    "insolh_aberrant": False,
                    "ray_sum": 0.0,
                    "heures_ray": 0,
                    "h_capteurs": {},
                }

            st = stations[sid]
            if st["alt"] is None and alt is not None:
                st["alt"] = round(alt)

            cle_heure = vtime[:13]
            if cle_heure in st["heures"]:
                continue
            st["heures"].add(cle_heure)

            def noter_capteur(cle):
                st["h_capteurs"].setdefault(cle, set()).add(cle_heure)

            heure = utc_vers_paris(vtime).strftime("%H:%M")

            # Température
            t_inst = k_to_c(get_col(obs, "t"))
            t_min = k_to_c(get_col(obs, "tn", "tn1", "t"))
            t_max = k_to_c(get_col(obs, "tx", "tx1", "t"))
            if t_inst is not None:
                st["vals_t"].append(t_inst)
            if t_min is not None or t_max is not None:
                st["heures_t"] += 1
                noter_capteur("Température")
            if t_min is not None and (st["tn"] is None or t_min < st["tn"]):
                st["tn"] = t_min
                st["h_tn"] = heure
            if t_max is not None and (st["tx"] is None or t_max > st["tx"]):
                st["tx"] = t_max
                st["h_tx"] = heure

            # Point de rosée
            if to_float(get_col(obs, "td")) is not None:
                st["heures_td"] += 1
                noter_capteur("Point de rosée")

            # Vent : 2 valeurs distinctes (vent moyen max 10 min + rafale 3 s OMM)
            vent_moy = ms_to_kmh(get_col(obs, "fxy", "ff"))
            raf = ms_to_kmh(get_col(obs, "raf", "rafper", "fxi3s", "fxi3s_per", "raf_per", "raf10", "fxi"))

            if vent_moy is not None or raf is not None:
                st["heures_vent"] += 1
                noter_capteur("Vent")
            if vent_moy is not None:
                if st["vent_moy_max"] is None or vent_moy > st["vent_moy_max"]:
                    st["vent_moy_max"] = vent_moy
                    st["h_vent_moy"] = heure
            if raf is not None:
                if st["raf_max"] is None or raf > st["raf_max"]:
                    st["raf_max"] = raf
                    st["h_raf"] = heure

            if to_float(get_col(obs, "dd")) is not None:
                st["heures_dd"] += 1
                noter_capteur("Direction vent")

            # Pluie (ignore les micro-valeurs négatives des pluvios à pesée)
            rr = to_float(get_col(obs, "rr1"))
            if rr is not None:
                st["heures_rr"] += 1
                if rr > 0:
                    st["pluie"] = round(st["pluie"] + rr, 1)

            # Humidité
            u_val = to_float(get_col(obs, "u"))
            if u_val is not None:
                st["vals_u"].append(round(u_val))
                noter_capteur("Humidité")

            # Pression (niveau mer)
            pmer = pa_to_hpa(get_col(obs, "pmer"))
            if pmer is not None:
                st["vals_pmer"].append(pmer)
                noter_capteur("Pression")

            # Insolation (minutes)
            insolh = to_float(get_col(obs, "insolh"))
            if insolh is not None:
                st["heures_insolh"] += 1
                noter_capteur("Insolation")
                st["insolh_sum"] = round(st["insolh_sum"] + insolh, 1)
                if insolh > 60:
                    st["insolh_aberrant"] = True

            # Rayonnement global (J/cm²)
            ray = to_float(get_col(obs, "glo", "ray_glo01"))
            if ray is not None:
                st["heures_ray"] += 1
                noter_capteur("Rayonnement")
                st["ray_sum"] = round(st["ray_sum"] + ray, 1)

            # Températures du sol & neige
            if to_float(get_col(obs, "t_10")) is not None:
                st["heures_t10"] += 1
                noter_capteur("T° sol -10cm")
            if to_float(get_col(obs, "t_20")) is not None:
                st["heures_t20"] += 1
                noter_capteur("T° sol -20cm")
            if to_float(get_col(obs, "t_50")) is not None:
                st["heures_t50"] += 1
                noter_capteur("T° sol -50cm")
            if to_float(get_col(obs, "t_100")) is not None:
                st["heures_t100"] += 1
                noter_capteur("T° sol -1m")
            if to_float(get_col(obs, "sss")) is not None:
                st["heures_neige"] += 1
                noter_capteur("Neige")

        print(f"[INFO] {dt_str} terminée ({len(stations)} stations)", flush=True)
        time.sleep(0.5)

    return stations, heures_reussies


def temp_corrigee_altitude(t_voisine, alt_voisine, alt_station):
    """Ramène la température d'une voisine à l'altitude de la station cible."""
    if alt_voisine is None or alt_station is None:
        return t_voisine
    return t_voisine - (alt_station - alt_voisine) * GRADIENT_C_PAR_M


def detecter_anomalies(stations, heures_utc):
    """Compare chaque station à ses voisines (<= 80 km) et détecte les capteurs figés, en dérive ou en manque."""
    liste = list(stations.values())
    anomalies_globales = []
    nb_heures = len(heures_utc)
    seuil_rouge_comp = max(1, nb_heures - 6)

    for st in liste:
        st["completude"] = len(st["heures"])
        st["heures_manquantes"] = [
            datetime.strptime(dt_str, "%Y-%m-%dT%H:%M:%SZ")
            .replace(tzinfo=timezone.utc)
            .astimezone(TZ_PARIS)
            .strftime("%Hh")
            for dt_str in heures_utc
            if dt_str[:13] not in st["heures"]
        ]
        st["u_min"] = min(st["vals_u"]) if st["vals_u"] else None
        st["u_med"] = round(statistics.median(st["vals_u"]), 1) if st["vals_u"] else None
        st["pmer_med"] = round(statistics.median(st["vals_pmer"]), 1) if st["vals_pmer"] else None

    for st in liste:
        st["anomalies"] = []

        # 0. Complétude globale (basée uniquement sur les heures où l'API a répondu)
        if st["completude"] < nb_heures:
            niv = "rouge" if st["completude"] <= seuil_rouge_comp else "orange"
            manques = st["heures_manquantes"]
            detail = f" ({', '.join(manques)})" if 0 < len(manques) <= 6 else ""
            st["anomalies"].append({
                "type": "completude",
                "niveau": niv,
                "msg": f"Complétude {st['completude']}/{nb_heures}h{detail}",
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
            st["anomalies"].append({
                "type": "humidite",
                "niveau": "orange",
                "msg": f"Hygro figé ({run_u}h identiques à {st['vals_u'][-1]}%)",
            })

        if st["insolh_aberrant"]:
            st["anomalies"].append({
                "type": "insolation",
                "niveau": "orange",
                "msg": "Insolation aberrante (> 60 min/h)",
            })

        if st["lat"] is None or st["lon"] is None:
            continue

        # Voisines dans un rayon max de 80 km, triées par distance
        voisines_triees = sorted(
            [
                v for v in liste
                if v["id"] != st["id"]
                and v["lat"] is not None
                and v["lon"] is not None
                and haversine_km(st["lat"], st["lon"], v["lat"], v["lon"]) <= RAYON_VOISINES_KM
            ],
            key=lambda v: haversine_km(st["lat"], st["lon"], v["lat"], v["lon"]),
        )
        voisines = voisines_triees[:5]

        # 1. Températures (corrigées de l'altitude)
        for champ, label in [("tn", "Tn"), ("tx", "Tx")]:
            vals_v = [
                temp_corrigee_altitude(v[champ], v["alt"], st["alt"])
                for v in voisines
                if v[champ] is not None
            ]
            if st[champ] is not None and len(vals_v) >= 3:
                med = statistics.median(vals_v)
                ecart = round(st[champ] - med, 1)
                if abs(ecart) >= 6.0:
                    niv = "rouge" if abs(ecart) >= 10.0 else "orange"
                    signe = "+" if ecart > 0 else ""
                    st["anomalies"].append({
                        "type": champ,
                        "niveau": niv,
                        "msg": f"{label} {signe}{ecart} °C vs voisines (méd. corr. {med:.1f} °C)",
                    })

        # 2. Pluviomètre : médiane voisines (<= 80 km) + gestion gel/neige
        risque_gel = st["tx"] is not None and st["tx"] <= 2.0
        vals_rr = [v["pluie"] for v in voisines if v["heures_rr"] >= 20 or v["pluie"] > 0]
        med_rr = statistics.median(vals_rr) if len(vals_rr) >= 3 else None

        if st["completude"] >= seuil_rouge_comp and st["heures_rr"] == 0 and (med_rr is not None and med_rr >= 3.0):
            st["anomalies"].append({
                "type": "pluie",
                "niveau": "orange" if risque_gel else "rouge",
                "msg": f"Pluvio sans rr1 (0/{nb_heures}h) vs {med_rr:.1f} mm" + (" (gel/neige)" if risque_gel else ""),
            })
        elif med_rr is not None:
            if st["pluie"] == 0 and med_rr >= 3.0:
                st["anomalies"].append({
                    "type": "pluie",
                    "niveau": "orange" if risque_gel else "rouge",
                    "msg": f"Pluvio 0 mm vs {med_rr:.1f} mm" + (" (gel/neige possible)" if risque_gel else " (voisines)"),
                })
            elif st["pluie"] > 0 and med_rr >= 10.0 and st["pluie"] < 0.5 * med_rr:
                pct = round((st["pluie"] / med_rr) * 100)
                suffixe = " — gel/neige possible" if risque_gel else ""
                st["anomalies"].append({
                    "type": "pluie",
                    "niveau": "orange",
                    "msg": f"Pluvio sous-estime ? : {st['pluie']} mm vs {med_rr:.1f} mm ({pct}%{suffixe})",
                })
            elif st["pluie"] >= 15.0 and med_rr == 0 and (st["pluie_radar"] is None or st["pluie_radar"] < 2.0):
                st["anomalies"].append({
                    "type": "pluie",
                    "niveau": "orange",
                    "msg": f"Pluie isolée : {st['pluie']} mm vs 0 mm (voisines)",
                })

        # 3. Vent (comparaison sur rafales 3 s en priorité, sinon vent moyen max)
        champ_vent = "raf_max" if st["raf_max"] is not None else "vent_moy_max"
        vals_v_vent = [v[champ_vent] for v in voisines if v[champ_vent] is not None]
        if st[champ_vent] is not None and len(vals_v_vent) >= 3:
            med_vent = statistics.median(vals_v_vent)
            if st[champ_vent] == 0 and med_vent >= 25.0:
                st["anomalies"].append({
                    "type": "vent",
                    "niveau": "rouge",
                    "msg": f"Anémo bloqué (0 km/h vs {med_vent:.0f} km/h)",
                })
            elif st[champ_vent] - med_vent >= 40.0:
                st["anomalies"].append({
                    "type": "vent",
                    "niveau": "orange",
                    "msg": f"Rafale aberrante ({st[champ_vent]} km/h vs {med_vent:.0f} km/h)",
                })

        # 4. Pression (dérive vs 5 plus proches voisines équipées <= 80 km)
        if st["pmer_med"] is not None and len(st["vals_pmer"]) >= 12:
            voisines_p = [v["pmer_med"] for v in voisines_triees if v["pmer_med"] is not None][:5]
            if len(voisines_p) >= 3:
                med_p = statistics.median(voisines_p)
                ecart_p = round(st["pmer_med"] - med_p, 1)
                if abs(ecart_p) >= 3.0:
                    niv = "rouge" if abs(ecart_p) >= 5.0 else "orange"
                    signe = "+" if ecart_p > 0 else ""
                    st["anomalies"].append({
                        "type": "pression",
                        "niveau": niv,
                        "msg": f"Dérive baro {signe}{ecart_p} hPa ({st['pmer_med']} vs {med_p:.1f} hPa)",
                    })

        # 5. Humidité (saturation prolongée ou dérive vs voisines équipées <= 80 km)
        if st["u_min"] is not None and len(st["vals_u"]) >= 18:
            voisines_u = [v for v in voisines_triees if v["u_min"] is not None and len(v["vals_u"]) >= 18][:5]
            if len(voisines_u) >= 3:
                med_u_min = statistics.median([v["u_min"] for v in voisines_u])
                med_u = statistics.median([v["u_med"] for v in voisines_u])
                if st["u_min"] >= 99 and med_u_min <= 80:
                    st["anomalies"].append({
                        "type": "humidite",
                        "niveau": "rouge",
                        "msg": f"Hygro saturé (min {st['u_min']}% vs {med_u_min:.0f}% voisines)",
                    })
                elif abs(st["u_med"] - med_u) >= 20:
                    ecart_u = round(st["u_med"] - med_u)
                    signe = "+" if ecart_u > 0 else ""
                    st["anomalies"].append({
                        "type": "humidite",
                        "niveau": "orange",
                        "msg": f"Dérive hygro {signe}{ecart_u}% (méd. {st['u_med']:.0f}% vs {med_u:.0f}%)",
                    })

        # 6. Insolation (uniquement si station équipée)
        if st["heures_insolh"] >= 10 and st["insolh_sum"] == 0:
            voisines_ins = [v["insolh_sum"] for v in voisines_triees if v["heures_insolh"] >= 10][:5]
            if len(voisines_ins) >= 3:
                med_ins = statistics.median(voisines_ins)
                if med_ins >= 180:
                    st["anomalies"].append({
                        "type": "insolation",
                        "niveau": "orange",
                        "msg": f"Héliographe muet/sale (0 min vs {med_ins:.0f} min voisines)",
                    })

        # 7. Rayonnement global (uniquement si station équipée)
        if st["heures_ray"] >= 10 and st["ray_sum"] == 0:
            voisines_ray = [v["ray_sum"] for v in voisines_triees if v["heures_ray"] >= 10][:5]
            if len(voisines_ray) >= 3:
                med_ray = statistics.median(voisines_ray)
                if med_ray >= 200:
                    st["anomalies"].append({
                        "type": "rayonnement",
                        "niveau": "orange",
                        "msg": f"Pyranomètre muet (0 vs {med_ray:.0f} J/cm² voisines)",
                    })

        # 8. Manques horaires sur TOUS les capteurs équipés (avec heure locale)
        if st["completude"] >= seuil_rouge_comp:
            capteurs_surveilles = [
                ("temp",        "Température"),
                ("temp",        "Point de rosée"),
                ("vent",        "Vent"),
                ("vent",        "Direction vent"),
                ("humidite",    "Humidité"),
                ("pression",    "Pression"),
                ("rayonnement", "Rayonnement"),
                ("insolation",  "Insolation"),
                ("sol",         "T° sol -10cm"),
                ("sol",         "T° sol -20cm"),
                ("sol",         "T° sol -50cm"),
                ("sol",         "T° sol -1m"),
                ("neige",       "Neige"),
            ]
            for type_cap, nom_cap in capteurs_surveilles:
                h_ok = st["h_capteurs"].get(nom_cap, set())
                nb_ok = len(h_ok)
                if 0 < nb_ok < st["completude"]:
                    manques_cap = [
                        datetime.strptime(dt_str, "%Y-%m-%dT%H:%M:%SZ")
                        .replace(tzinfo=timezone.utc)
                        .astimezone(TZ_PARIS)
                        .strftime("%Hh")
                        for dt_str in heures_utc
                        if dt_str[:13] in st["heures"] and dt_str[:13] not in h_ok
                    ]
                    manquantes = len(manques_cap)
                    detail = ", ".join(manques_cap) if manquantes <= 6 else f"{nb_ok}/{st['completude']}h"
                    st["anomalies"].append({
                        "type": type_cap,
                        "niveau": "rouge" if manquantes >= 6 else "orange",
                        "msg": f"Manque {nom_cap} ({detail})",
                    })

        if st["anomalies"]:
            anomalies_globales.append({
                "id": st["id"],
                "dept": st["dept"],
                "anomalies": st["anomalies"],
            })

    # Nettoyage des listes et compteurs temporaires pour garder un veille.json léger
    for st in liste:
        for cle_tmp in (
            "heures", "h_capteurs", "vals_t", "vals_u", "vals_pmer", "insolh_aberrant",
            "heures_td", "heures_dd", "heures_t10", "heures_t20",
            "heures_t50", "heures_t100", "heures_neige",
        ):
            st.pop(cle_tmp, None)

    return liste, anomalies_globales


def main():
    now_utc = datetime.now(timezone.utc)
    # Si on lance avant H+25 (ex. run manuel à H+05), on reste à H-1 pour éviter les faux positifs
    decalage = 1 if now_utc.minute < 25 else 0
    h_fin = now_utc.replace(minute=0, second=0, microsecond=0) - timedelta(hours=decalage)
    heures_utc = [(h_fin - timedelta(hours=i)).strftime("%Y-%m-%dT%H:00:00Z") for i in range(23, -1, -1)]
    date_str = (now_utc - timedelta(days=1)).strftime("%Y-%m-%d")

    stations, heures_reussies = collecter_obs_24h(heures_utc)
    liste_stations, anomalies = detecter_anomalies(stations, heures_reussies)

    heures_ref = heures_reussies if heures_reussies else heures_utc
    p_debut_loc = utc_vers_paris(heures_ref[0]).strftime("%d/%m %Hh")
    p_fin_loc = utc_vers_paris(heures_ref[-1]).strftime("%d/%m %Hh")

    sortie = {
        "date_veille": date_str,
        "periode_utc": f"{heures_ref[0]} -> {heures_ref[-1]}",
        "periode_locale": f"{p_debut_loc} → {p_fin_loc}",
        "nb_heures": len(heures_reussies),
        "genere_le_utc": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "nb_stations": len(liste_stations),
        "nb_anomalies": len(anomalies),
        "anomalies": anomalies,
        "stations": liste_stations,
    }

    with open("veille.json", "w", encoding="utf-8") as f:
        json.dump(sortie, f, ensure_ascii=False, separators=(",", ":"))

    print(f"OK : veille.json généré ({heures_utc[0]} -> {heures_utc[-1]}) : {len(liste_stations)} stations, {len(anomalies)} anomalies", flush=True)


if __name__ == "__main__":
    main()
