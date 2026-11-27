# ss.lv dzīvokļu monitors

Darbojas GitHub Actions ik pēc ~10 min: sūta paziņojumus (ntfy) par jauniem atbilstošiem sludinājumiem un seko cenām.

## Kur ko redzēt
- **[TRACKED.md](TRACKED.md)**: visi atrastie / monitorētie sludinājumi ar cenu vēsturi.
- **Issues**: katrs sludinājums, kuram nospiedi "Monitorēt". Cenu izmaiņas tiek pievienotas kā komentāri.

## Kā monitorēt sludinājumu
- Paziņojumā nospied **Monitorēt** un pēc tam GitHub lapā nospied **Create / Submit new issue**, VAI
- TRACKED.md tabulā nospied **Monitorēt**, VAI
- izveido jaunu Issue ar virsrakstu, kas sākas ar `[monitorēt]`, un tekstā ieliec jebkuru ss.lv sludinājuma saiti.

Lai pārtrauktu monitorēt, aizver attiecīgo Issue.

Ja monitorētā sludinājuma cena samazinās, saņemsi 📉 paziņojumu. Ja sludinājums tiek dzēsts, saņemsi 🗑️ paziņojumu.

## Kritēriju maiņa
Rediģē `config.json` (zīmulīša ikona → *Commit changes*):
- `url`: ss.lv saraksts, piem. `.../flats/riga/all/sell/` (visa Rīga, pārdod)
- `price_min/max`, `rooms_min/max`, `area_min/max`, `floor_min/max`
- `districts_exclude`: rajoni, kurus izlaist
- `series`: ja norādīts, tikai šīs sērijas (piem. `["Hrušč."]`)
- `keywords_any` / `keywords_exclude`: vārdi aprakstā
- `target_price`: 🎯 atzīme sludinājumiem līdz šai cenai
- `preferred_series`: ⭐ atzīme (pēc noklusējuma hruščovkas)
- `tracking.track_days`: cik dienas automātiski sekot atrasto sludinājumu cenām
- `tracking.price_check_hours`: cik bieži pārbaudīt cenu

## Paziņojumi
Telefonā ntfy lietotnē jābūt abonētai tēmai, kas saglabāta noslēpumā `NTFY_TOPIC` (Settings → Secrets and variables → Actions).

## Manuāla palaišana
Atver Actions → *ss.lv monitors* → **Run workflow**.
