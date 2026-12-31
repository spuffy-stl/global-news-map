"""Regenerate app/country_names.json (SMA-1092): every taxonomy country's
display name in each non-English UI language, for the ?lang= country-page
<title>/meta/OG tags.

Names come from CLDR via node's Intl.DisplayNames (full ICU ships with
node), keyed by the ISO-3166 alpha-2 code of the country's ADMIN name in
the bundled Natural Earth GeoJSON. English stays the taxonomy label, so
English pages are unchanged. Re-run after adding a country to sources.yaml:

    python3 scripts/make_country_names.py

Static data only — the app never calls a provider for these names.
"""
import json
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app import config, i18n  # noqa: E402

OUT = os.path.join(ROOT, "app", "country_names.json")
# Taxonomy countries missing from the 110m GeoJSON (too small, or a
# different ADMIN spelling there).
ISO_OVERRIDES = {"Serbia": "RS", "Bahrain": "BH", "Singapore": "SG"}
# Where CLDR's name is not what people search for, the common short form.
NAME_OVERRIDES = {
    "de": {"United States of America": "USA"},
    "ru": {"United States of America": "США"},
    "tr": {"United States of America": "ABD"},
    "ja": {"United States of America": "アメリカ"},
    "hi": {"United States of America": "अमेरिका"},
}
# CLDR locale per UI language where the bare code is ambiguous.
LOCALES = {"zh": "zh-Hans"}

_NODE = r"""
const req = JSON.parse(require("fs").readFileSync(0, "utf8"));
const out = {};
for (const [lang, locale] of Object.entries(req.langs)) {
  const dn = new Intl.DisplayNames([locale], { type: "region", fallback: "none" });
  out[lang] = {};
  for (const [admin, iso] of Object.entries(req.codes)) {
    const name = dn.of(iso);
    if (name) out[lang][admin] = name;
  }
}
process.stdout.write(JSON.stringify(out));
"""


def main():
    with open(config.GEOJSON_PATH, encoding="utf-8") as f:
        features = json.load(f)["features"]
    iso = {}
    for feat in features:
        p = feat["properties"]
        code = p.get("ISO_A2_EH") or p.get("ISO_A2")
        if code and code != "-99":
            iso[p["ADMIN"]] = code
    iso.update(ISO_OVERRIDES)
    codes = {}
    for _cont, _region, country in config.iter_countries():
        admin = country["name"]
        if admin not in iso:
            sys.exit(f"no ISO code for {admin!r}; add it to ISO_OVERRIDES")
        codes[admin] = iso[admin]
    langs = {code: LOCALES.get(code, code) for code in i18n.LANGUAGES if code != i18n.DEFAULT_LANG}
    res = subprocess.run(["node", "-e", _NODE], input=json.dumps({"langs": langs, "codes": codes}),
                         capture_output=True, text=True, check=True)
    names = json.loads(res.stdout)
    for lang, table in NAME_OVERRIDES.items():
        names[lang].update(table)
    for lang, table in names.items():
        missing = sorted(set(codes) - set(table))
        if missing:
            sys.exit(f"{lang}: no CLDR name for {missing}")
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump({lang: dict(sorted(t.items())) for lang, t in names.items()},
                  f, ensure_ascii=False, indent=1, sort_keys=True)
        f.write("\n")
    print(f"wrote {OUT}: {len(codes)} countries x {len(names)} languages")


if __name__ == "__main__":
    main()
