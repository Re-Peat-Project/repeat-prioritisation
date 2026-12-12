"""2026 burned peat from Sentinel-2 without Earth Engine: the method of final_burned.py, run locally on Planetary Computer images.

  python -m repeat_prioritisation.national.final_burned_local --config configs/examples/national_profile.yaml --khg KHG.61.11.01 [...]
         [--all] [--workers 2] [--chunk-km 20]

Same rule as final.burned_s2 (Gaveau, Descals & Salim 2026; KLHK dNBR protocol), with these differences, all forced by leaving Earth
Engine: images are Sentinel-2 L2A from Microsoft Planetary Computer (no login), the cloud mask is the L2A scene classification (SCL:
cloud, cirrus, cloud shadow, saturated and no-data removed) instead of Cloud Score+, and fires come from the local FIRMS files
(VIIRS S-NPP nominal/high, MODIS confidence >= 30; NOAA-20 is not among them).

Per KHG, on its peat (the dashboard outline; the whole KHG where KLH shows no peat), in chunks of --chunk-km on the KHG's UTM grid at
scale_m (20 m): for each month from three months before January to the last month, the median and the post_percentile (20th) NBR of
the month's clear looks, NBR = (B08 - B12) / (B08 + B12) on surface reflectance (DN - 1000, processing baseline >= 04.00). For month m:
pre = median of the three previous monthly medians, post = the month's 20th percentile, drop = pre - post; kept where a fire was
detected within viirs_m / modis_m in months m-3..m. Two layers are kept, as in the Earth Engine stage A: the largest drop over the
months with post < -0.10, and with post < +0.10 (the two post_max of the grid). Each dnbr_min of the grid is then a threshold on them;
patches under min_patch_ha are removed (8-connected) per KHG. Writes final_inputs/burned_s2_local/<khg>.tif (band 1: largest drop x
1000 with post < -0.10, band 2: with post < 0.10, band 3: month of that drop for band 1; 0 = none) and <khg>.json, then
burned_s2_local.csv for all KHG done.
"""
from __future__ import annotations

import argparse
import json
import math
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

import numpy as np
import pandas as pd

MONTH0 = "2025-10"          # three months before January

import os
for _k, _v in {"GDAL_HTTP_MAX_RETRY": "5", "GDAL_HTTP_RETRY_DELAY": "3", "GDAL_HTTP_TIMEOUT": "60", "GDAL_DISABLE_READDIR_ON_OPEN": "EMPTY_DIR",
               "CPL_VSIL_CURL_ALLOWED_EXTENSIONS": ".tif", "VSI_CACHE": "TRUE", "GDAL_HTTP_MULTIRANGE": "YES", "GDAL_HTTP_MERGE_CONSECUTIVE_RANGES": "YES"}.items():
    os.environ.setdefault(_k, _v)
os.environ.setdefault("GDAL_HTTP_VERSION", "2")


def _months(year: int, last: int) -> list[str]:
    out = [f"{year - 1}-{m:02d}" for m in (10, 11, 12)] + [f"{year}-{m:02d}" for m in range(1, last + 1)]
    return out


def _fires(data: Path, year: int):
    """Fire points (lon, lat, month index from MONTH0) of VIIRS S-NPP (nominal/high) and MODIS (>= 30), Oct of year-1 to Dec of year."""
    import pyogrio
    fr = []
    def add(df, conf_ok, label):
        d = pd.to_datetime(df["acq_date"])
        k = (d.dt.year - (year - 1)) * 12 + d.dt.month - 10
        ok = conf_ok & (k >= 0)
        fr.append(pd.DataFrame({"lon": df.loc[ok, "longitude"].astype(float), "lat": df.loc[ok, "latitude"].astype(float),
                                "k": k[ok].astype(int), "src": label}))
    cols = ["latitude", "longitude", "acq_date", "confidence"]
    old = pyogrio.read_dataframe(data / "hotspot_viirs_snpp_2012_2025.gpkg", columns=cols, read_geometry=False,
                                 where=f"acq_date >= '{year - 1}-10-01'")
    sp = pyogrio.read_dataframe(data / "hotspot_viirs_snpp_sp_2026.gpkg", columns=cols, read_geometry=False)
    nrt = pyogrio.read_dataframe(data / "hotspot_viirs_snpp_nrt_2026.gpkg", columns=cols, read_geometry=False)
    last_sp = pd.to_datetime(sp.acq_date).max()
    nrt = nrt[pd.to_datetime(nrt.acq_date) > last_sp]
    for df in (old, sp, nrt):
        add(df, ~df.confidence.astype(str).str.lower().str.startswith("l"), "viirs")
    mo = pyogrio.read_dataframe(data / "hotspot_modis_nrt_2026.gpkg", columns=cols, read_geometry=False)
    add(mo, pd.to_numeric(mo.confidence, errors="coerce") >= 30, "modis")
    return pd.concat(fr, ignore_index=True)


def _fire_mask(fires: pd.DataFrame, k_lo: int, k_hi: int, crs, transform, shape, bc) -> np.ndarray:
    """True within viirs_m of a VIIRS or modis_m of a MODIS fire of months k_lo..k_hi (EDT on the chunk grid)."""
    from pyproj import Transformer
    from scipy.ndimage import distance_transform_edt
    f = fires[(fires.k >= k_lo) & (fires.k <= k_hi)]
    out = np.zeros(shape, bool)
    if not len(f):
        return out
    x, y = Transformer.from_crs(4326, crs, always_xy=True).transform(f.lon.values, f.lat.values)
    res = transform.a
    for src, rad in (("viirs", bc["viirs_m"]), ("modis", bc["modis_m"])):
        s = (f.src.values == src)
        if not s.any():
            continue
        c = ((x[s] - transform.c) / res).astype(int)
        r = ((y[s] - transform.f) / transform.e).astype(int)
        pad = int(math.ceil(rad / res)) + 1
        ok = (c >= -pad) & (c < shape[1] + pad) & (r >= -pad) & (r < shape[0] + pad)
        if not ok.any():
            continue
        g = np.ones((shape[0] + 2 * pad, shape[1] + 2 * pad), bool)
        g[r[ok] + pad, c[ok] + pad] = False
        d = distance_transform_edt(g) * res
        out |= d[pad:-pad, pad:-pad] <= rad
    return out


def _load_month(items, bbox_ll, crs, res, geobox):
    """Monthly median and 20th-percentile NBR of the clear looks, on the chunk geobox (float32, NaN where never clear)."""
    import odc.stac
    if not items:
        return None, None, 0
    ds = odc.stac.load(items, bands=["B08", "B12", "SCL"], geobox=geobox, groupby="solar_day", resampling={"B08": "average", "*": "nearest"},
                       chunks=None, fail_on_error=True, pool=16)      # 16 parallel reads: ~8x faster than serial (latency-bound)
    b8 = ds.B08.values.astype(np.float32) - 1000
    b12 = ds.B12.values.astype(np.float32) - 1000
    scl = ds.SCL.values
    clear = np.isin(scl, [2, 4, 5, 6, 7]) & (ds.B08.values > 0) & (ds.B12.values > 0)
    with np.errstate(invalid="ignore", divide="ignore"):
        nbr = (b8 - b12) / (b8 + b12)
    nbr[~clear | ~np.isfinite(nbr)] = np.nan
    n = int(clear.any(axis=(1, 2)).sum())
    import warnings
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        return np.nanmedian(nbr, axis=0), np.nanpercentile(nbr, 20, axis=0), n


def one_khg(kid: str, geom_wkt: str, cfg_bc: dict, data: str, out: str, year: int, last: int, chunk_km: float) -> dict:
    import planetary_computer
    import pystac_client
    import rasterio
    import shapely
    import shapely.wkt
    import shapely.ops
    from odc.geo.geobox import GeoBox
    from odc.geo.crs import CRS
    from rasterio.features import rasterize
    from scipy.ndimage import label
    t0 = time.time()
    outp = Path(out)
    if (outp / f"{kid}.json").exists():
        return json.loads((outp / f"{kid}.json").read_text(encoding="utf-8"))
    g = shapely.wkt.loads(geom_wkt)
    lon, lat = g.centroid.x, g.centroid.y
    epsg = (32700 if lat < 0 else 32600) + int((lon + 180) // 6) + 1
    from pyproj import Transformer
    gu = shapely.ops.transform(Transformer.from_crs(4326, epsg, always_xy=True).transform, g)
    res = float(cfg_bc["scale_m"])
    x0, y0, x1, y1 = gu.bounds
    x0, y0 = math.floor(x0 / res) * res, math.floor(y0 / res) * res
    x1, y1 = math.ceil(x1 / res) * res, math.ceil(y1 / res) * res
    W, H = int((x1 - x0) / res), int((y1 - y0) / res)
    from affine import Affine
    T = Affine(res, 0, x0, 0, -res, y1)
    peat = rasterize([(gu, 1)], out_shape=(H, W), transform=T, dtype="uint8").astype(bool)
    months = _months(year, last)
    fires = _fires(Path(data), year)
    cat = pystac_client.Client.open("https://planetarycomputer.microsoft.com/api/stac/v1")      # items signed per read: tokens expire
    drop_m, drop_p, mon = (np.zeros((H, W), np.int16) for _ in range(3))
    obs = np.zeros((H, W), bool)
    no_fire = np.zeros((H, W), bool)          # peat of chunks with no fire in any window: not read, burned = 0 by the rule
    n_looks = 0
    step = int(chunk_km * 1000 / res)
    for r0 in range(0, H, step):
        for c0 in range(0, W, step):
            h, w = min(step, H - r0), min(step, W - c0)
            pk = peat[r0:r0 + h, c0:c0 + w]
            if not pk.any():
                continue
            Tc = T * Affine.translation(c0, r0)
            ck = outp / "chunks" / f"{kid}_{r0}_{c0}.npz"
            if ck.exists():
                z = np.load(ck)
                drop_m[r0:r0 + h, c0:c0 + w], drop_p[r0:r0 + h, c0:c0 + w], mon[r0:r0 + h, c0:c0 + w] = z["dm"], z["dp"], z["mo"]
                obs[r0:r0 + h, c0:c0 + w], no_fire[r0:r0 + h, c0:c0 + w] = z["ob"], z["nf"]
                n_looks += int(z["nl"])
                continue
            gb = GeoBox((h, w), Tc, CRS(f"EPSG:{epsg}"))
            cb = shapely.box(Tc.c, Tc.f + Tc.e * h, Tc.c + res * w, Tc.f)
            bb = shapely.ops.transform(Transformer.from_crs(epsg, 4326, always_xy=True).transform, cb).bounds
            # no fire near the chunk in a month's window: that month cannot be burned (the rule needs a fire), so it is not read
            fire_k = [i for i in range(3, len(months)) if _fire_mask(fires, i - 3, i, epsg, Tc, (h, w), cfg_bc)[pk].any()]
            need = sorted({months[j] for i in fire_k for j in range(i - 3, i + 1)})
            if not fire_k:
                no_fire[r0:r0 + h, c0:c0 + w] = pk
                ck.parent.mkdir(exist_ok=True)
                np.savez_compressed(ck, dm=np.zeros((h, w), np.int16), dp=np.zeros((h, w), np.int16), mo=np.zeros((h, w), np.int16),
                                    ob=np.zeros((h, w), bool), nf=pk, nl=0)
                continue
            items = list(cat.search(collections=["sentinel-2-l2a"], bbox=bb, datetime=f"{months[0]}-01/{year}-{last:02d}-{[31,28,31,30,31,30,31,31,30,31,30,31][last-1]}",
                                    query={"eo:cloud_cover": {"lt": 90}}).items())
            for it in items:
                pb = str(it.properties.get("s2:processing_baseline", "05.00"))
                assert float(pb) >= 4.0, f"processing baseline {pb}: offset differs"
            by_m = {}
            for it in items:
                by_m.setdefault(it.datetime.strftime("%Y-%m"), []).append(it)
            med, p20 = {}, {}
            n_looks_chunk = 0
            for m in months:
                if m not in need:
                    med[m], p20[m] = None, None
                    continue
                tm = time.time()
                for k in range(4):
                    try:
                        md, pp, n = _load_month([planetary_computer.sign(it) for it in by_m.get(m, [])], bb, epsg, res, gb)
                        break
                    except Exception as e:   # noqa: BLE001  transient read errors: retry the month
                        print(f"  {kid} {m} read error, retry {k + 1}: {str(e)[:120]}", flush=True)
                        if k == 3:
                            raise
                        time.sleep(20 * (k + 1))
                print(f"  {kid} chunk {r0 // step},{c0 // step} {m}: {len(by_m.get(m, []))} items, {n} looks, {time.time() - tm:.0f} s", flush=True)
                n_looks += n
                n_looks_chunk += n
                med[m], p20[m] = md, pp
            bm = np.full((h, w), -32768, np.int16); bp = bm.copy(); mm = np.zeros((h, w), np.int16)
            for i in fire_k:
                pre = [med[months[j]] for j in (i - 3, i - 2, i - 1) if med[months[j]] is not None]
                post = p20[months[i]]
                if not pre or post is None:
                    continue
                import warnings
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", RuntimeWarning)
                    before = np.nanmedian(np.stack(pre), axis=0)
                drop = before - post
                obs[r0:r0 + h, c0:c0 + w] |= np.isfinite(post) & pk
                fm = _fire_mask(fires, i - 3, i, epsg, Tc, (h, w), cfg_bc)
                ok = np.isfinite(drop) & fm & pk
                dv = np.where(ok, np.round(drop * 1000), -32768).astype(np.int16)
                m10 = ok & (post < -0.10)
                newm = m10 & (dv > bm)
                bm = np.where(newm, dv, bm); mm = np.where(newm, i - 2, mm)        # month number of the year (1 = January)
                bp = np.where(ok & (post < 0.10) & (dv > bp), dv, bp)
            drop_m[r0:r0 + h, c0:c0 + w] = np.maximum(bm, 0)
            drop_p[r0:r0 + h, c0:c0 + w] = np.maximum(bp, 0)
            mon[r0:r0 + h, c0:c0 + w] = mm
            ck.parent.mkdir(exist_ok=True)
            np.savez_compressed(ck, dm=drop_m[r0:r0 + h, c0:c0 + w], dp=drop_p[r0:r0 + h, c0:c0 + w], mo=mm, ob=obs[r0:r0 + h, c0:c0 + w],
                                nf=no_fire[r0:r0 + h, c0:c0 + w], nl=n_looks_chunk)
    px_ha = res * res / 1e4
    npx = int(math.ceil(cfg_bc["min_patch_ha"] / px_ha))
    st8 = np.ones((3, 3), int)
    rec = {"khg_code": kid, "peat_ha": float(peat.sum() * px_ha), "obs_share": float(obs.sum() / max(peat.sum(), 1)),
           "no_fire_share": float(no_fire.sum() / max(peat.sum(), 1)), "looks": n_looks,
           "epsg": epsg, "seconds": round(time.time() - t0)}
    for t in cfg_bc["dnbr_grid"]:
        for pm, arr in (("m10", drop_m), ("p10", drop_p)):
            b = arr > int(round(t * 1000))
            lab, n = label(b, structure=st8)
            if n:
                sz = np.bincount(lab.ravel()); keep = sz >= npx; keep[0] = False
                b = keep[lab]
            rec[f"b_{int(round(t * 100))}_{pm}_ha"] = float((b & peat).sum() * px_ha)
    with rasterio.open(outp / f"{kid}.tif", "w", driver="GTiff", height=H, width=W, count=3, dtype="int16", crs=f"EPSG:{epsg}", transform=T,
                       nodata=0, compress="deflate", tiled=True) as d:
        d.write(np.where(peat, drop_m, 0), 1); d.write(np.where(peat, drop_p, 0), 2); d.write(np.where(peat, mon, 0), 3)
        d.set_band_description(1, "largest NBR drop x1000, post < -0.10, fire nearby"); d.set_band_description(2, "same, post < 0.10")
        d.set_band_description(3, "month of the band-1 drop (1 = January)")
    (outp / f"{kid}.json").write_text(json.dumps(rec, indent=1), encoding="utf-8")
    return rec


def main(argv=None):
    import copy
    import yaml
    import shapely
    from repeat_prioritisation.national import profile as P
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", required=True)
    ap.add_argument("--khg", nargs="*", default=[])
    ap.add_argument("--all", action="store_true", help="every KHG with peat (and the whole-KHG cases)")
    ap.add_argument("--last-month", type=int, default=10)
    ap.add_argument("--workers", type=int, default=2)
    ap.add_argument("--chunk-km", type=float, default=20)
    a = ap.parse_args(argv)
    cfg = copy.deepcopy(P.DEFAULTS)
    P._merge(cfg, yaml.safe_load(Path(a.config).read_text(encoding="utf-8")))
    cfg = P._expand(cfg)
    bc = cfg["final"]["burned_s2"]
    NP = Path(cfg["out"])
    out = NP / "final_inputs" / "burned_s2_local"
    out.mkdir(parents=True, exist_ok=True)
    feats = {}
    for ln in (NP / "tiles" / "src" / "peat.geojsonl").read_text(encoding="utf-8").splitlines():
        if ln.strip():
            f = json.loads(ln)
            feats[f["properties"]["k"]] = shapely.geometry.shape(f["geometry"])
    fk = pd.read_csv(NP / "final" / "final_khg.csv")
    wk = set(fk.loc[fk.whole_khg.fillna(False).astype(bool), "khg_code"])
    for kid, g in zip(*(lambda k: (k.khg_id, k.geometry.values))(P.load_khg(cfg, wk))):
        feats[kid] = g.simplify(0.001, preserve_topology=True)
    todo = sorted(feats) if a.all else a.khg
    bcd = {k: bc[k] for k in ("viirs_m", "modis_m", "min_patch_ha", "scale_m", "dnbr_grid")}
    year = int(bc["year"])
    rows = []
    with ProcessPoolExecutor(a.workers) as ex:
        fut = {ex.submit(one_khg, k, shapely.make_valid(feats[k]).wkt, bcd, str(cfg["data"]), str(out), year, a.last_month, a.chunk_km): k for k in todo}
        for f in as_completed(fut):
            k = fut[f]
            try:
                r = f.result()
                rows.append(r)
                print(k, f"{r['peat_ha']:,.0f} ha peat, burned {r['b_20_m10_ha']:,.0f} ha, clear {r['obs_share']:.0%}, {r['seconds']} s", flush=True)
            except Exception as e:  # noqa: BLE001
                print(k, "FAILED", type(e).__name__, str(e)[:200], flush=True)
    done = [json.loads(p.read_text(encoding="utf-8")) for p in out.glob("*.json")]
    pd.DataFrame(done).to_csv(out.parent / "burned_s2_local.csv", index=False, float_format="%.6g")
    print(f"{len(done)} KHG in {out.parent / 'burned_s2_local.csv'}")


if __name__ == "__main__":
    main()
