import json
import math
import os
import statistics
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

API_KEY = os.environ["METEOFRANCE_API_KEY"]

# Tous les départements de France métropolitaine (01 à 95 + Corse)
DEPTS = [f"{i:02d}" for i in range(1, 96) if i != 20] + ["2A", "2B"]

BASE_OBS_URL = "https://public-api.meteofrance.fr/public/DPPaquetObs/v1/paquet/horaire"


def haversine_km(lat1, lon1, lat2, lon2):
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def k_to_c(val):
    if val is None:
        return None
    return round(val - 273.15, 1) if val > 150 else round(val, 1)


def ms_to_kmh(val):
    return round(val * 3.6, 1) if val is not None else None


def fetch_json(url):
    req = urllib.request.Request(url, headers={"apikey": API_KEY, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="ignore")[:200]
        raise RuntimeError(f"HTTP {e.code} : {detail}")


def collecter_obs_veille(date_cible_str):
    """Récupère les paquets horaires (GeoJSON) pour chaque département et filtre sur J-1 (UTC)."""
    stations = {}

    for dept in DEPTS:
        url = f"{BASE_OBS_URL}?id_departement={dept}&format=geojson"
        try:
            data = fetch_json(url)
        except Exception as e:
            print(f"[WARN] Échec département {dept} : {e}")
            time.sleep(0.7)
            continue

        # Extraction des observations depuis GeoJSON (FeatureCollection) ou liste JSON
        items = data.get("features", []) if isinstance(data, dict) else (data if isinstance(data, list) else [])

        for item in items:
            if isinstance(item, dict) and "properties" in item:
                obs = item.get("properties") or {}
                coords = (item.get("geometry") or {}).get("coordinates") or [None, None]
                lon = coords[0] if len(coords) > 0 else obs.get("lon")
                lat = coords[1] if len(coords) > 1 else obs.get("lat")
            else:
                obs = item
                lat = obs.get("lat")
                lon = obs.get("lon")

            vtime = str(obs.get("validity_time") or "")
            if not vtime.startswith(date_cible_str):
                continue

            sid = str(obs.get("geo_id_insee") or obs.get("id_station") or "")
            if not sid:
                continue

            if sid not in stations:
                stations[sid] = {
                    "id": sid,
                    "dept": dept,
                    "lat": lat,
                    "lon": lon,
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
                }

            st = stations[sid]
            heure = vtime[11:16]
            st["heures"].add(vtime[:13])

            t_min = k_to_c(obs.get("tn") if obs.get("tn") is not None else obs.get("t"))
            t_max = k_to_c(obs.get("tx") if obs.get("tx") is not None else obs.get("t"))
            if t_min is not None or t_max is not None:
                st["heures_t"] += 1
            if t_min is not None and (st["tn"] is None or t_min < st["tn"]):
                st["tn"] = t_min
                st["h_tn"] = heure
            if t_max is not None and (st["tx"] is None or t_max > st["tx"]):
                st["tx"] = t_max
                st["h_tx"] = heure

            raf_raw = obs.get("fxi") if obs.get("fxi") is not None else obs.get("fxy")
            raf = ms_to_kmh(raf_raw)
            if raf is not None:
                st["heures_vent"] += 1
                if st["raf_max"] is None or raf > st["raf_max"]:
                    st["raf_max"] = raf
                    st["h_raf"] = heure

            rr = obs.get("rr1")
            if rr is not None:
                st["heures_rr"] += 1
                st["pluie"] = round(st["pluie"] + float(rr), 1)

        time.sleep(0.7)

    return stations


def detecter_anomalies(stations):
    """Compare chaque station à la médiane de ses 5 voisines les plus proches."""
    liste = list(stations.values())
    anomalies_globales = []

    for st in liste:
        st["completude"] = len(st["heures"])
        del st["heures"]
        st["anomalies"] = []

        if st["completude"] < 24:
            niv = "rouge" if st["completude"] <= 18 else "orange"
            st["anomalies"].append({
                "type": "completude",
                "niveau": niv,
                "msg": f"Complétude {st['completude']}/24h",
            })

        if st["lat"] is None or st["lon"] is None:
            continue

        voisines = sorted(
            [v for v in liste if v["id"] != st["id"] and v["lat"] is not None and v["lon"] is not None],
            key=lambda v: haversine_km(st["lat"], st["lon"], v["lat"], v["lon"]),
        )[:5]

        for champ, label in [("tn", "Tn"), ("tx", "Tx")]:
            vals_v = [v[champ] for v in voisines if v[champ] is not None]
            if st[champ] is not None and len(vals_v) >= 3:
                med = statistics.median(vals_v)
                ecart = round(st[champ] - med, 1)
                if abs(ecart) >= 6.0:
                    niv = "rouge" if abs(ecart) >= 10.0 else "orange"
                    signe = "+" if ecart > 0 else ""
                    st["anomalies"].append({
                        "type": champ,
                        "niveau": niv,
                        "msg": f"{label} {signe}{ecart} °C vs voisines (méd. {med:.1f} °C)",
                    })

        vals_rr = [v["pluie"] for v in voisines if v["heures_rr"] >= 20]
        if len(vals_rr) >= 3:
            med_rr = statistics.median(vals_rr)
            if st["pluie"] == 0 and med_rr >= 3.0:
                st["anomalies"].append({
                    "type": "pluie",
                    "niveau": "rouge",
                    "msg": f"Pluvio suspect : 0 mm vs {med_rr:.1f} mm (voisines)",
                })
            elif st["pluie"] >= 15.0 and med_rr == 0 and (st["pluie_radar"] is None or st["pluie_radar"] < 2.0):
                st["anomalies"].append({
                    "type": "pluie",
                    "niveau": "orange",
                    "msg": f"Pluie isolée : {st['pluie']} mm vs 0 mm (voisines)",
                })

        vals_raf = [v["raf_max"] for v in voisines if v["raf_max"] is not None]
        if st["raf_max"] is not None and len(vals_raf) >= 3:
            med_raf = statistics.median(vals_raf)
            if st["raf_max"] == 0 and med_raf >= 25.0:
                st["anomalies"].append({
                    "type": "vent",
                    "niveau": "rouge",
                    "msg": f"Anémo bloqué (0 km/h vs {med_raf:.0f} km/h)",
                })
            elif st["raf_max"] - med_raf >= 40.0:
                st["anomalies"].append({
                    "type": "vent",
                    "niveau": "orange",
                    "msg": f"Rafale aberrante ({st['raf_max']} km/h vs {med_raf:.0f} km/h)",
                })

        if st["anomalies"]:
            anomalies_globales.append({
                "id": st["id"],
                "dept": st["dept"],
                "anomalies": st["anomalies"],
            })

    return liste, anomalies_globales


def main():
    hier = datetime.now(timezone.utc) - timedelta(days=1)
    date_str = hier.strftime("%Y-%m-%d")

    stations = collecter_obs_veille(date_str)
    liste_stations, anomalies = detecter_anomalies(stations)

    sortie = {
        "date_veille": date_str,
        "genere_le_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "nb_stations": len(liste_stations),
        "nb_anomalies": len(anomalies),
        "anomalies": anomalies,
        "stations": liste_stations,
    }

    with open("veille.json", "w", encoding="utf-8") as f:
        json.dump(sortie, f, ensure_ascii=False, separators=(",", ":"))

    print(f"OK : veille.json généré pour {date_str} ({len(liste_stations)} stations, {len(anomalies)} anomalies)")


if __name__ == "__main__":
    main()
