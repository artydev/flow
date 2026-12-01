"""Les trois workflows publics (code postal, entreprise, risques d'une adresse), sans réseau.

Le code Python de l'étape « resultat » est extrait du YAML et exécuté avec un faux urllib : on vérifie la ligne
FLOWPORTAL_RESULT produite, puis que PublicAccess la transmet au visiteur sous forme d'événement « result ».
Les réponses simulées reprennent la structure réelle de Géorisques et du géocodeur de l'IGN (relevées en ligne) ;
celles de l'API Géo et de Recherche d'entreprises suivent leur documentation, sans appel réel ici.
"""

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.parse
import urllib.error
import urllib.request
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import fp_eel                                  # noqa: E402
import public_access as pa                     # noqa: E402


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def run_step(workflow: str, saisie_file: str, saisie: str, responses: dict) -> str:
    """Exécute l'étape « resultat » ; `responses` : morceau d'URL → objet JSON (ou Exception). Renvoie stdout."""
    spec = yaml.safe_load((ROOT / "workflows" / workflow).read_text(encoding="utf-8"))
    step = next(s for s in spec["steps"] if s["id"] == "resultat")
    code = step["code"].replace("{{run_id}}", "t")
    calls = []

    def fake_urlopen(request, timeout=None):
        url = request.full_url if hasattr(request, "full_url") else str(request)
        calls.append(url)
        for fragment, payload in responses.items():
            if fragment in url:
                if isinstance(payload, Exception):
                    raise payload
                return FakeResponse(json.dumps(payload).encode("utf-8"))
        raise AssertionError("appel réseau inattendu : " + url)

    old_cwd, real = os.getcwd(), urllib.request.urlopen
    out = io.StringIO()
    with tempfile.TemporaryDirectory() as tmp:
        os.chdir(tmp)
        try:
            Path("output/t").mkdir(parents=True)
            fichiers = saisie_file if isinstance(saisie_file, dict) else {saisie_file: saisie}
            for nom, texte in fichiers.items():
                Path("output/t", nom).write_text(texte, encoding="utf-8")
            urllib.request.urlopen = fake_urlopen
            with contextlib.redirect_stdout(out):
                try:
                    exec(compile(code, "<workflow>", "exec"), {"__name__": "__main__"})
                except SystemExit:
                    pass
        finally:
            urllib.request.urlopen = real
            os.chdir(old_cwd)
    run_step.calls = calls
    return out.getvalue()


def result_of(stdout: str) -> dict:
    found = pa.RESULT_MARKER.search(stdout)
    assert found, "aucune ligne FLOWPORTAL_RESULT dans : " + stdout
    return json.loads(found.group(1))


class FakeApp:
    class PORTAL:
        pass

    def __init__(self):
        self._run_busy = type("E", (), {"is_set": lambda s: False, "set": lambda s: None, "clear": lambda s: None})()

    def portal_run(self, filename, inputs=None):
        return {"ok": True}

    def portal_stop(self):
        return {"ok": True}


def public_event_for(stdout: str):
    public = pa.PublicAccess(FakeApp(), fp_eel.EventHub(), ["x.yaml"], abandon_seconds=60)
    token = public.start("1.1.1.1", "x.yaml")["token"]
    public.on_engine_event({"type": "step_done", "output": stdout})
    events = [json.loads(data) for _, data in public.hub._buffer]
    public._finish(token, {"type": "done"})
    return [e for e in events if e.get("type") == "result"]


class CommuneTests(unittest.TestCase):
    def test_postal_code_lists_the_communes(self):
        lyon = [{"nom": "Lyon", "code": "69123", "population": 519127,
                 "departement": {"code": "69", "nom": "Rhône"}, "region": {"code": "84", "nom": "Auvergne-Rhône-Alpes"}}]
        out = run_step("commune-code-postal.yaml", "code_postal.txt", "69001", {"geo.api.gouv.fr": lyon})
        data = result_of(out)
        self.assertEqual(data["rows"][0][0], "Lyon")
        self.assertIn("519 127 habitants", data["rows"][0][1])
        self.assertIn("Rhône (69)", data["rows"][0][1])
        self.assertIn("codePostal=69001", run_step.calls[0])
        self.assertEqual(len(public_event_for(out)), 1)

    def test_invalid_input_never_reaches_the_network(self):
        out = run_step("commune-code-postal.yaml", "code_postal.txt", "69001; rm -rf /", {})
        self.assertEqual(result_of(out)["title"], "Code postal invalide")
        self.assertEqual(run_step.calls, [])

    def test_unknown_postal_code_and_network_error_are_friendly(self):
        self.assertIn("Aucune commune", result_of(run_step("commune-code-postal.yaml", "code_postal.txt", "00000", {"geo.api": []}))["note"])
        out = run_step("commune-code-postal.yaml", "code_postal.txt", "69001", {"geo.api": OSError("boom")})
        self.assertEqual(result_of(out)["title"], "Service momentanément indisponible")
        self.assertNotIn("boom", out)


class FicheCommuneTests(unittest.TestCase):
    VILLERS = {"nom": "Villers-Cotterêts", "code": "02810", "codesPostaux": ["02600"], "population": 10500,
               "surface": 3310.0, "centre": {"type": "Point", "coordinates": [3.0905, 49.2567]},
               "departement": {"code": "02", "nom": "Aisne"}, "region": {"code": "32", "nom": "Hauts-de-France"}}

    def fiche(self, texte, reponse):
        return run_step("fiche-commune.yaml", "commune.txt", texte, {"geo.api.gouv.fr": reponse})

    def test_single_exact_match_gives_a_full_sheet(self):
        out = self.fiche("villers-cotterets", [self.VILLERS, {"nom": "Villers-Cotterêts-sur-X", "code": "99999"}])
        data = result_of(out)
        lignes = dict(data["rows"])
        self.assertEqual(data["title"], "Fiche de Villers-Cotterêts")
        self.assertEqual(lignes["Code INSEE"], "02810")
        self.assertEqual(lignes["Code postal"], "02600")
        self.assertEqual(lignes["Département"], "Aisne (02)")
        self.assertEqual(lignes["Population"], "10\u202f500 habitants")
        self.assertEqual(lignes["Superficie"], "33,1 km²")                    # 3 310 ha
        self.assertEqual(lignes["Densité"], "317 hab./km²")
        self.assertEqual(lignes["Centre de la commune"], "49.25670, 3.09050")
        self.assertTrue(data["link"]["url"].startswith("https://www.openstreetmap.org/?mlat=49.256700"))
        self.assertIn("nom=villers-cotterets", run_step.calls[0])
        self.assertEqual(len(public_event_for(out)), 1)

    def test_several_communes_ask_for_the_department(self):
        data = result_of(self.fiche("Saint-Denis", [
            {"nom": "Saint-Denis", "code": "93066", "population": 150000, "codesPostaux": ["93200"], "departement": {"code": "93", "nom": "Seine-Saint-Denis"}},
            {"nom": "Saint-Denis", "code": "97411", "population": 150000, "codesPostaux": ["97400"], "departement": {"code": "974", "nom": "La Réunion"}}]))
        self.assertEqual(data["title"], "Plusieurs communes correspondent")
        self.assertEqual(data["rows"][0][0], "Saint-Denis (93)")
        self.assertIn("93", data["note"])
        self.fiche("Saint-Denis 93", [])
        self.assertIn("codeDepartement=93", run_step.calls[0])
        self.fiche("Vaux 2a", [])
        self.assertIn("codeDepartement=2A", run_step.calls[0])

    def test_fallback_on_http_400_missing_fields_and_odd_values(self):
        erreur = urllib.error.HTTPError("u", 400, "bad", {}, None)
        out = run_step("fiche-commune.yaml", "commune.txt", "Lyon",
                       {"codesPostaux": erreur, "geo.api.gouv.fr": [{"nom": "Lyon", "code": "69123", "population": 519127,
                                                                      "departement": {"code": "69", "nom": "Rhône"}}]})
        lignes = dict(result_of(out)["rows"])
        self.assertEqual(lignes["Population"], "519\u202f127 habitants")
        self.assertNotIn("Superficie", lignes)
        bizarre = dict(self.VILLERS, population="beaucoup", surface=-5, centre={"coordinates": ["x", 1]}, codesPostaux=None)
        data = result_of(self.fiche("Villers-Cotterêts", [bizarre]))
        self.assertNotIn("Population", dict(data["rows"]))
        self.assertNotIn("link", data)

    def test_invalid_unknown_and_outage(self):
        self.assertEqual(result_of(self.fiche("a", []))["title"], "Nom de commune invalide")
        self.assertEqual(run_step.calls, [])
        self.assertEqual(result_of(self.fiche("Zzzzville", []))["title"], "Commune introuvable")
        out = self.fiche("Lyon", OSError("boom"))
        self.assertEqual(result_of(out)["title"], "Service momentanément indisponible")
        self.assertNotIn("boom", out)
        data = result_of(self.fiche("__import__('os')", []))                # traité comme un simple nom, jamais évalué
        self.assertEqual(data["title"], "Commune introuvable")


class EntrepriseTests(unittest.TestCase):
    SAMPLE = {"results": [{"siren": "123456789", "nom_complet": "EXEMPLE SAS", "etat_administratif": "A",
                           "date_creation": "2001-02-03", "siege": {"adresse": "1 RUE DU TEST 75001 PARIS"}}]}

    def test_company_result_and_official_link(self):
        out = run_step("recherche-entreprise.yaml", "entreprise.txt", "Exemple", {"recherche-entreprises.api.gouv.fr": self.SAMPLE})
        data = result_of(out)
        self.assertEqual(data["rows"][0][0], "EXEMPLE SAS")
        self.assertIn("SIREN 123456789", data["rows"][0][1])
        self.assertIn("en activité", data["rows"][0][1])
        self.assertEqual(data["link"]["url"], "https://annuaire-entreprises.data.gouv.fr/entreprise/123456789")
        self.assertEqual(len(public_event_for(out)), 1)

    def test_query_is_url_encoded(self):
        run_step("recherche-entreprises.yaml".replace("entreprises", "entreprise"), "entreprise.txt", "a&b=c d",
                 {"recherche-entreprises.api.gouv.fr": {"results": []}})
        self.assertIn("q=a%26b%3Dc+d", run_step.calls[0])

    def test_no_result_and_bad_siren_link_are_handled(self):
        out = run_step("recherche-entreprise.yaml", "entreprise.txt", "zzzz", {"recherche-entreprises": {"results": []}})
        self.assertEqual(result_of(out)["title"], "Aucune entreprise trouvée")
        odd = {"results": [{"siren": "../evil", "nom_complet": "X"}]}
        data = result_of(run_step("recherche-entreprise.yaml", "entreprise.txt", "x y", {"recherche-entreprises": odd}))
        self.assertNotIn("link", data)


class RisquesTests(unittest.TestCase):
    GEO = {"features": [{"geometry": {"type": "Point", "coordinates": [4.835705, 45.763985]},
                         "properties": {"label": "18bis Rue de la République 69002 Lyon"}}]}
    RISQUES = {"url": "https://www.georisques.gouv.fr/mes-risques/rapport2?x=1",
               "risquesNaturels": {
                   "inondation": {"present": True, "libelle": "Inondation", "libelleStatutAdresse": "Risque Existant",
                                  "libelleStatutCommune": "Risque Existant"},
                   "avalanche": {"present": False, "libelle": "Avalanche", "libelleStatutAdresse": None}},
               "risquesTechnologiques": {
                   "icpe": {"present": True, "libelle": "ICPE", "libelleStatutAdresse": "Risque non Concerne",
                            "libelleStatutCommune": "Risque Concerne"}}}

    def test_only_present_risks_are_listed_and_coordinates_are_chained(self):
        out = run_step("risques-adresse.yaml", "adresse.txt", "18 rue de la République Lyon",
                       {"data.geopf.fr": self.GEO, "georisques.gouv.fr": self.RISQUES})
        data = result_of(out)
        self.assertEqual([r[0] for r in data["rows"]], ["Inondation", "ICPE"])
        self.assertEqual(data["rows"][0][1], "Existant")
        self.assertIn("latlon=4.835705%2C45.763985", run_step.calls[1])      # longitude puis latitude
        self.assertTrue(data["link"]["url"].startswith("https://www.georisques.gouv.fr/"))
        self.assertIn("errial.georisques.gouv.fr", data["note"])
        self.assertEqual(len(public_event_for(out)), 1)

    def test_foreign_report_link_is_dropped_and_unknown_address_handled(self):
        evil = dict(self.RISQUES, url="https://evil.example/phish")
        data = result_of(run_step("risques-adresse.yaml", "adresse.txt", "Lyon", {"data.geopf.fr": self.GEO, "georisques": evil}))
        self.assertNotIn("link", data)
        out = run_step("risques-adresse.yaml", "adresse.txt", "zzzzzz", {"data.geopf.fr": {"features": []}})
        self.assertEqual(result_of(out)["title"], "Adresse introuvable")


class CarburantTests(unittest.TestCase):
    GEO = {"features": [{"geometry": {"type": "Point", "coordinates": [4.8357, 45.7640]},
                         "properties": {"label": "Lyon"}}]}
    STATIONS = {"results": [
        {"adresse": "12 RUE DU TEST", "ville": "LYON", "cp": "69003", "geom": {"lon": 4.85, "lat": 45.76},
         "gazole_prix": 1.659, "gazole_maj": "2026-11-30T07:41:00+00:00"},
        {"adresse": "AVENUE X", "ville": "VILLEURBANNE", "cp": "69100", "geom": {"lon": 4.88, "lat": 45.77},
         "gazole_prix": 1.689, "gazole_maj": "2026-11-29T20:00:00+00:00"}]}

    def lancer(self, carburant="Gazole", stations=None):
        return run_step("carburant-moins-cher.yaml", {"adresse.txt": "Lyon", "carburant.txt": carburant}, None,
                        {"data.geopf.fr": self.GEO, "data.economie.gouv.fr": stations or self.STATIONS})

    def test_cheapest_stations_sorted_with_distance_and_map_link(self):
        out = self.lancer()
        data = result_of(out)
        self.assertEqual(data["rows"][0][0], "1,659 €/L")
        self.assertIn("12 Rue Du Test, 69003 Lyon", data["rows"][0][1])
        self.assertRegex(data["rows"][0][1], r"· \d+\.\d km")
        self.assertIn("prix du 2026-11-30", data["rows"][0][1])
        self.assertTrue(data["link"]["url"].startswith("https://www.openstreetmap.org/?mlat=45.76"))
        self.assertTrue(data["title"].startswith("Gazole"))
        self.assertEqual(len(public_event_for(out)), 1)

    def test_query_uses_fuel_column_and_radius(self):
        self.lancer("sp 98")
        url = urllib.parse.unquote_plus(run_step.calls[1])
        self.assertIn("sp98_prix is not null", url)
        self.assertIn("order_by=sp98_prix", url)
        self.assertIn("within_distance(geom, geom'POINT(4.8357 45.764)', 10km)", url)

    def test_unknown_fuel_is_refused_before_any_request(self):
        for bad in ("gazole') OR 1=1 --", "kérosène", ""):
            out = run_step("carburant-moins-cher.yaml", {"adresse.txt": "Lyon", "carburant.txt": bad}, None, {})
            self.assertEqual(result_of(out)["title"], "Carburant inconnu")
            self.assertEqual(run_step.calls, [])

    def test_no_station_and_outage(self):
        self.assertIn("Aucune station", result_of(self.lancer(stations={"results": []}))["note"])
        out = run_step("carburant-moins-cher.yaml", {"adresse.txt": "Lyon", "carburant.txt": "e10"}, None,
                       {"data.geopf.fr": self.GEO, "data.economie.gouv.fr": OSError("boom")})
        self.assertEqual(result_of(out)["title"], "Service momentanément indisponible")

    def test_odd_records_are_skipped(self):
        odd = {"results": [{"gazole_prix": None}, {"gazole_prix": "abc", "geom": None},
                           {"adresse": "A", "ville": "B", "cp": "1", "gazole_prix": 1.7}]}
        data = result_of(self.lancer(stations=odd))
        self.assertEqual(len(data["rows"]), 1)
        self.assertNotIn("link", data)


def rows_of(workflow, files):
    out = run_step(workflow, files, None, {})
    assert run_step.calls == [], "un calculateur ne doit faire aucun appel réseau"
    return result_of(out)


def montant(texte):
    """« 1 160,92 € » → 1160.92"""
    return float(texte.replace("€", "").replace(" ", "").replace(" ", "").replace(",", "."))


class TvaTests(unittest.TestCase):
    def calcul(self, valeur, sens, taux):
        return rows_of("calcul-tva.yaml", {"montant.txt": valeur, "sens.txt": sens, "taux.txt": taux})

    def test_ht_to_ttc_for_every_rate(self):
        attendu = {"20": ("20,00 €", "120,00 €"), "10": ("10,00 €", "110,00 €"),
                   "5,5": ("5,50 €", "105,50 €"), "2,1": ("2,10 €", "102,10 €")}
        for taux, (tva, ttc) in attendu.items():
            rows = dict(self.calcul("100", "HT", taux)["rows"])
            self.assertEqual(rows["Montant HT"], "100,00 €", taux)
            self.assertIn(tva, [v for k, v in rows.items() if k.startswith("TVA")], taux)
            self.assertEqual(rows["Montant TTC"], ttc, taux)

    def test_ttc_to_ht_and_totals_add_up(self):
        rows = dict(self.calcul("120", "ttc", "20 %")["rows"])
        self.assertEqual((rows["Montant HT"], rows["Montant TTC"]), ("100,00 €", "120,00 €"))
        for valeur in ("1 234,56", "0,01", "99999,99"):
            for sens in ("HT", "TTC"):
                r = dict(self.calcul(valeur, sens, "5,5")["rows"])
                tva = next(v for k, v in r.items() if k.startswith("TVA"))
                self.assertAlmostEqual(montant(r["Montant HT"]) + montant(tva), montant(r["Montant TTC"]), places=2)

    def test_french_number_formats_and_bad_input(self):
        self.assertEqual(dict(self.calcul("1 250,50 €", "HT", "20")["rows"])["Montant TTC"], "1 500,60 €")
        for valeur, sens, taux in (("abc", "HT", "20"), ("-5", "HT", "20"), ("100", "autre", "20"),
                                   ("100", "HT", "19"), ("100", "HT", "__import__('os')"), ("1e9", "HT", "20")):
            data = self.calcul(valeur, sens, taux)
            self.assertEqual(data["rows"], [], (valeur, sens, taux))
            self.assertTrue(data["note"], (valeur, sens, taux))          # un message explique l'erreur


class PretTests(unittest.TestCase):
    def calcul(self, capital, taux, duree):
        return rows_of("mensualite-pret.yaml", {"capital.txt": capital, "taux.txt": taux, "duree.txt": duree})

    @staticmethod
    def amortissement(capital, taux, mois):
        """Vérification indépendante : on rembourse mois par mois en cherchant la mensualité qui solde le prêt."""
        r, bas, haut = taux / 100 / 12, 0.0, capital * 2
        for _ in range(200):
            m = (bas + haut) / 2
            reste = capital
            for _ in range(mois):
                reste = reste * (1 + r) - m
            bas, haut = (m, haut) if reste > 0 else (bas, m)
        return m

    def test_monthly_payment_matches_an_independent_amortisation(self):
        rows = dict(self.calcul("200000", "3,5", "20")["rows"])
        attendu = self.amortissement(200000, 3.5, 240)
        self.assertAlmostEqual(montant(rows["Mensualité"]), attendu, delta=0.01)
        self.assertEqual(rows["Nombre de mensualités"], "240")
        total = montant(rows["Total remboursé"])
        self.assertAlmostEqual(total, attendu * 240, delta=1)
        self.assertAlmostEqual(montant(rows["Coût total des intérêts"]), total - 200000, delta=0.02)

    def test_zero_rate_and_limits(self):
        rows = dict(self.calcul("12000", "0", "1")["rows"])
        self.assertEqual(rows["Mensualité"], "1 000,00 €")
        self.assertEqual(rows["Coût total des intérêts"], "0,00 €")
        for capital, taux, duree in (("50", "3", "10"), ("1000", "31", "10"), ("1000", "3", "0"), ("1000", "3", "51"),
                                     ("x", "3", "10"), ("1000", "3", "10; rm")):
            self.assertEqual(self.calcul(capital, taux, duree)["rows"], [], (capital, taux, duree))


class EpargneTests(unittest.TestCase):
    def calcul(self, capital, versement, taux, duree):
        return rows_of("epargne-interets-composes.yaml",
                       {"capital.txt": capital, "versement.txt": versement, "taux.txt": taux, "duree.txt": duree})

    def test_matches_the_closed_form_formula(self):
        rows = dict(self.calcul("1000", "100", "3", "10")["rows"])
        i, n = 1.03 ** (1 / 12) - 1, 120
        final = 1000 * 1.03 ** 10 + 100 * ((1 + i) ** n - 1) / i
        self.assertAlmostEqual(montant(rows["Montant final"]), final, delta=0.01)
        self.assertEqual(rows["Total versé"], "13 000,00 €")
        self.assertAlmostEqual(montant(rows["Intérêts gagnés"]), final - 13000, delta=0.02)

    def test_zero_rate_and_single_contributions(self):
        rows = dict(self.calcul("0", "50", "0", "2")["rows"])
        self.assertEqual((rows["Montant final"], rows["Intérêts gagnés"]), ("1 200,00 €", "0,00 €"))
        rows = dict(self.calcul("10000", "0", "2", "5")["rows"])
        self.assertAlmostEqual(montant(rows["Montant final"]), 10000 * 1.02 ** 5, delta=0.01)

    def test_bad_input_is_refused(self):
        for args in (("0", "0", "3", "10"), ("1000", "100", "-1", "10"), ("1000", "100", "31", "10"),
                     ("1000", "100", "3", "61"), ("abc", "100", "3", "10"), ("1000", "100", "3", "0")):
            self.assertEqual(self.calcul(*args)["rows"], [], args)

    def test_results_reach_the_public_page(self):
        out = run_step("epargne-interets-composes.yaml",
                       {"capital.txt": "1000", "versement.txt": "100", "taux.txt": "3", "duree.txt": "10"}, None, {})
        self.assertEqual(len(public_event_for(out)), 1)


class RemiseTests(unittest.TestCase):
    def calc(self, texte):
        return rows_of("remise-pourcentages.yaml", {"calcul.txt": texte})

    def test_single_discount_increase_and_cumulated_discounts(self):
        data = self.calc("80 -30%")
        self.assertEqual(data["title"], "Prix final : 56,00 €")
        self.assertEqual(dict(data["rows"])["Écart"], "-24,00 €")
        self.assertEqual(self.calc("80 +20%")["title"], "Prix final : 96,00 €")
        data = self.calc("80 -30% -10%")
        self.assertEqual(dict(data["rows"])["Prix final"], "50,40 €")
        self.assertEqual(dict(data["rows"])["Variation totale"], "-37 %")        # et non -40 %
        self.assertIn("se multiplient", data["note"])
        self.assertEqual(dict(self.calc("19,99 € -15 %")["rows"])["Prix final"], "16,99 €")   # 16,9915 arrondi
        self.assertEqual(self.calc("1 200 -50%")["title"], "Prix final : 600,00 €")

    def test_percentage_of_amount_evolution_and_price_before_discount(self):
        data = self.calc("15% de 240")
        self.assertEqual(dict(data["rows"])["Résultat"], "36,00")
        data = self.calc("80 56")
        self.assertEqual(data["title"], "Évolution : -30 %")
        self.assertIn("+42,86 %", data["note"])                                  # pour revenir à 80
        self.assertEqual(self.calc("80 -> 100")["title"], "Évolution : +25 %")
        data = self.calc("56 après -30%")
        self.assertEqual(dict(data["rows"])["Prix avant"], "80,00 €")

    def test_edge_cases_and_inert_input(self):
        self.assertEqual(self.calc("80 -100%")["title"], "Prix final : 0,00 €")
        for texte in ("80 -101%", "0 5", "56 après -100%", "", "bonjour", "__import__('os')", "80 -30%%", "1e9 -5%",
                      "9" * 13 + " -5%", "80 -3 0 %x"):
            data = self.calc(texte)
            self.assertEqual(data["title"], "Calcul impossible", texte)
            self.assertTrue(data["note"], texte)


class DistanceTests(unittest.TestCase):
    def geo(self, lon, lat, label):
        return {"features": [{"geometry": {"type": "Point", "coordinates": [lon, lat]}, "properties": {"label": label}}]}

    def lancer(self, depart="Paris", arrivee="Lyon", route=None, extra=None):
        reponses = {"q=Paris": self.geo(2.3522, 48.8566, "Paris"), "q=Lyon": self.geo(4.8357, 45.7640, "Lyon"),
                    "navigation/itineraire": route if route is not None else {"distance": 465.2, "duration": 280.0}}
        reponses.update(extra or {})
        return run_step("distance-villes.yaml", {"depart.txt": depart, "arrivee.txt": arrivee}, None, reponses)

    def test_great_circle_and_route_are_shown(self):
        out = self.lancer()
        data = result_of(out)
        lignes = dict(data["rows"])
        self.assertEqual(data["title"], "Paris → Lyon")
        self.assertRegex(lignes["À vol d'oiseau"], r"^39\d km$")                # Paris-Lyon : environ 392 km
        self.assertEqual(lignes["Par la route"], "465 km")
        self.assertEqual(lignes["Durée en voiture"], "4 h 40 min")
        self.assertTrue(data["link"]["url"].startswith("https://www.openstreetmap.org/directions?"))
        self.assertEqual(len(public_event_for(out)), 1)

    def test_route_request_uses_only_numbers_from_the_geocoder(self):
        self.lancer("Paris", "Lyon")
        url = urllib.parse.unquote_plus(run_step.calls[2])
        self.assertIn("start=2.352200,48.856600", url)
        self.assertIn("end=4.835700,45.764000", url)

    def test_route_in_meters_and_hours_is_converted_and_absurd_values_are_dropped(self):
        lignes = dict(result_of(self.lancer(route={"distance": 465200, "duration": 4.5, "distanceUnit": "meter",
                                                   "timeUnit": "hour"}))["rows"])
        self.assertEqual(lignes["Par la route"], "465 km")
        self.assertEqual(lignes["Durée en voiture"], "4 h 30 min")
        data = result_of(self.lancer(route={"distance": 465200, "duration": 280}))      # mètres non annoncés : incohérent
        self.assertNotIn("Par la route", dict(data["rows"]))
        self.assertIn("n'a pas pu être calculée", data["note"])

    def test_route_failure_keeps_the_straight_line(self):
        data = result_of(self.lancer(route={"erreur": "x"}))
        self.assertIn("À vol d'oiseau", dict(data["rows"]))
        data = result_of(self.lancer(extra={"navigation/itineraire": OSError("boom")}))
        self.assertIn("À vol d'oiseau", dict(data["rows"]))

    def test_same_place_unknown_place_short_input_and_outage(self):
        data = result_of(self.lancer("Paris", "Paris", extra={"q=Paris": self.geo(2.3522, 48.8566, "Paris")}))
        self.assertEqual(dict(data["rows"])["À vol d'oiseau"], "0,0 km")
        self.assertNotIn("Par la route", dict(data["rows"]))
        out = run_step("distance-villes.yaml", {"depart.txt": "Paris", "arrivee.txt": "Zzzz"}, None,
                       {"q=Paris": self.geo(2.35, 48.85, "Paris"), "q=Zzzz": {"features": []}})
        self.assertEqual(result_of(out)["title"], "Lieu introuvable")
        out = run_step("distance-villes.yaml", {"depart.txt": "a", "arrivee.txt": "Lyon"}, None, {})
        self.assertEqual(result_of(out)["title"], "Saisie incomplète")
        self.assertEqual(run_step.calls, [])
        out = run_step("distance-villes.yaml", {"depart.txt": "Paris", "arrivee.txt": "Lyon"}, None,
                       {"data.geopf.fr": OSError("down")})
        self.assertIn("OSError", result_of(out)["note"])


class BornesTests(unittest.TestCase):
    GEO = {"features": [{"geometry": {"type": "Point", "coordinates": [3.0905, 49.2567]},
                         "properties": {"label": "Villers-Cotterêts"}}]}
    OVERPASS = {"elements": [
        {"type": "node", "lat": 49.2700, "lon": 3.0900, "tags": {"amenity": "charging_station", "name": "Parking Mairie",
         "operator": "Ma Borne", "socket:type2": "2", "socket:type2:output": "22 kW", "capacity": "2", "fee": "yes",
         "addr:housenumber": "3", "addr:street": "Rue du Test"}},
        {"type": "way", "center": {"lat": 49.2570, "lon": 3.0910}, "tags": {"amenity": "charging_station",
         "operator": "Rapide SA", "socket:type2_combo": "4", "socket:type2_combo:output": "150000", "capacity": "1"}},
        {"type": "node", "lat": 49.2568, "lon": 3.0906, "tags": {"amenity": "charging_station", "access": "private"}},
        {"type": "node", "tags": {"amenity": "charging_station"}},
    ]}

    def lancer(self, adresse="Villers-Cotterêts", overpass=None):
        return run_step("bornes-recharge.yaml", {"adresse.txt": adresse}, None,
                        {"data.geopf.fr": self.GEO, "overpass-api.de": self.OVERPASS if overpass is None else overpass})

    def test_nearest_first_private_and_broken_entries_skipped_details_shown(self):
        out = self.lancer()
        data = result_of(out)
        self.assertEqual(len(data["rows"]), 2)                               # privée et sans position écartées
        premiere, seconde = data["rows"]
        self.assertRegex(premiere[0], r"^0,\d km · nord-est$")
        self.assertTrue(seconde[0].endswith("· nord"))
        self.assertIn("Rapide SA", premiere[1])
        self.assertIn("prises : 4 × CCS", premiere[1])
        self.assertIn("jusqu'à 150 kW", premiere[1])                         # sortie en watts convertie
        self.assertIn("1 point de charge", premiere[1])
        self.assertIn("Parking Mairie", seconde[1])
        for attendu in ("exploitée par Ma Borne", "2 × Type 2", "jusqu'à 22 kW", "2 points de charge", "payant", "3 Rue du Test"):
            self.assertIn(attendu, seconde[1])
        self.assertIn("OpenStreetMap", data["note"])
        self.assertTrue(data["link"]["url"].startswith("https://www.openstreetmap.org/?mlat=49.257"))
        self.assertEqual(len(public_event_for(out)), 1)

    def test_sparse_stations_say_what_is_missing(self):
        pauvres = {"elements": [
            {"type": "node", "lat": 49.2600, "lon": 3.0905, "tags": {"amenity": "charging_station"}},
            {"type": "node", "lat": 49.2500, "lon": 3.0905, "tags": {"amenity": "charging_station", "name": "Mouv Oise",
             "operator": "Mouv Oise", "opening_hours": "24/7", "addr:city": "Crépy"}}]}
        lignes = result_of(self.lancer(overpass=pauvres))["rows"]
        self.assertIn("Borne sans nom", lignes[0][1])
        self.assertIn("non renseignés sur OpenStreetMap", lignes[0][1])
        self.assertTrue(lignes[0][0].endswith("· nord"))
        self.assertTrue(lignes[1][0].endswith("· sud"))
        self.assertIn("ouverte 24 h/24", lignes[1][1])
        self.assertNotIn("exploitée par", lignes[1][1])                      # même nom que l'exploitant : pas de doublon
        self.assertIn("non renseignés", lignes[1][1])
        self.assertTrue(all(len(v) <= 300 for _l, v in lignes))

    def test_overpass_query_uses_geocoded_numbers_and_identifies_the_app(self):
        self.lancer("x'; out;//")
        url = urllib.parse.unquote_plus(run_step.calls[1])
        self.assertIn('(around:5000,49.256700,3.090500)', url)
        self.assertNotIn("x'", url)                                           # la saisie n'entre jamais dans la requête

    def test_falls_back_to_next_server_when_first_refuses(self):
        out = self.lancer(overpass=OSError("429"))                           # première instance en échec...
        self.assertEqual(result_of(out)["title"], "Service momentanément indisponible")
        out = run_step("bornes-recharge.yaml", {"adresse.txt": "Lyon"}, None,
                       {"data.geopf.fr": self.GEO, "overpass-api.de": OSError("429"), "overpass.private.coffee": self.OVERPASS})
        self.assertEqual(len(result_of(out)["rows"]), 2)                     # ...la seconde répond
        self.assertEqual([u.split("/api/")[0].split("//")[1] for u in run_step.calls[1:]],
                         ["overpass-api.de", "overpass.private.coffee"])

    def test_empty_result_short_address_and_outage(self):
        self.assertIn("Aucune borne", result_of(self.lancer(overpass={"elements": []}))["note"])
        out = run_step("bornes-recharge.yaml", {"adresse.txt": "a"}, None, {})
        self.assertEqual(result_of(out)["title"], "Adresse trop courte")
        self.assertEqual(run_step.calls, [])
        out = run_step("bornes-recharge.yaml", {"adresse.txt": "Lyon"}, None,
                       {"data.geopf.fr": self.GEO, "overpass-api.de": OSError("429"),
                        "overpass.private.coffee": OSError("x"), "ovp.dresel.systems": OSError("y")})
        self.assertEqual(result_of(out)["title"], "Service momentanément indisponible")
        self.assertEqual(result_of(out)["note"].count("OSError"), 3)         # la cause de chaque échec est indiquée
        out = run_step("bornes-recharge.yaml", {"adresse.txt": "Lyon"}, None, {"data.geopf.fr": {"features": []}})
        self.assertEqual(result_of(out)["title"], "Adresse introuvable")


class FeriesTests(unittest.TestCase):
    def feries(self, annee):
        return rows_of("jours-feries.yaml", {"annee.txt": annee})

    def test_known_years_including_easter_based_days(self):
        rows = dict(self.feries("2026")["rows"])
        self.assertEqual(len(rows), 11)
        self.assertEqual(rows["Lundi de Pâques"], "lundi 6 avril")          # Pâques 2026 : 5 avril
        self.assertEqual(rows["Ascension"], "jeudi 14 mai")
        self.assertEqual(rows["Lundi de Pentecôte"], "lundi 25 mai")
        self.assertEqual(rows["Jour de l'an"], "jeudi 1er janvier")
        rows = dict(self.feries("2027")["rows"])
        self.assertEqual(rows["Lundi de Pâques"], "lundi 29 mars")          # Pâques 2027 : 28 mars
        self.assertEqual(dict(self.feries("2024")["rows"])["Lundi de Pâques"], "lundi 1er avril")

    def test_bad_years(self):
        for valeur in ("abc", "1899", "2101", "20 26x", "__import__('os')", ""):
            data = self.feries(valeur)
            self.assertEqual(data["rows"], [], valeur)
            self.assertTrue(data["note"], valeur)


class OuvresTests(unittest.TestCase):
    def compte(self, debut, fin):
        return rows_of("jours-ouvres.yaml", {"debut.txt": debut, "fin.txt": fin})

    def test_one_week_and_one_holiday(self):
        data = self.compte("06/04/2026", "10/04/2026")          # lundi de Pâques -> vendredi
        rows = dict(data["rows"])
        self.assertEqual(rows["Jours ouvrés (lundi au vendredi)"], "4")
        self.assertEqual(rows["Jours fériés en semaine"], "1")
        self.assertEqual(data["title"], "4 jours ouvrés")

    def test_full_year_2026(self):
        rows = dict(self.compte("01/01/2026", "31/12/2026")["rows"])
        self.assertEqual(rows["Jours calendaires"], "365")
        # 261 jours de semaine en 2026, moins 9 fériés en semaine (le 15 août et la Toussaint tombent un week-end)
        self.assertEqual(rows["Jours fériés en semaine"], "9")
        self.assertEqual(rows["Jours ouvrés (lundi au vendredi)"], "252")

    def test_same_day_formats_and_errors(self):
        self.assertEqual(self.compte("2026-11-30", "30/11/2026")["title"], "1 jour ouvré")
        self.assertEqual(self.compte("25/12/2026", "25/12/2026")["title"], "0 jour ouvré")
        for debut, fin in (("31/02/2026", "01/03/2026"), ("abc", "01/03/2026"), ("10/03/2026", "01/03/2026"),
                           ("01/01/1800", "01/03/2026"), ("01/01/1900", "01/01/2100"), ("__import__('os')", "01/01/2026")):
            data = self.compte(debut, fin)
            self.assertEqual(data["rows"], [], (debut, fin))
            self.assertTrue(data["note"], (debut, fin))


class CategoryDeclaredTests(unittest.TestCase):
    PUBLICS = ["carte-lieu", "commune-code-postal", "recherche-entreprise", "risques-adresse", "carburant-moins-cher",
               "calcul-tva", "mensualite-pret", "epargne-interets-composes", "jours-feries", "jours-ouvres", "bornes-recharge", "distance-villes", "remise-pourcentages", "fiche-commune"]

    def test_every_public_workflow_declares_a_short_category(self):
        for name in self.PUBLICS:
            spec = yaml.safe_load((ROOT / "workflows" / (name + ".yaml")).read_text(encoding="utf-8"))
            category = spec.get("category")
            self.assertIsInstance(category, str, name)
            self.assertTrue(0 < len(category) <= 40, name)


class CleanResultTests(unittest.TestCase):
    def test_bounds_and_types(self):
        data = pa.clean_result(json.dumps({"title": "T" * 500, "rows": [["a", "b"]] * 100 + [["seul"], "x"],
                                           "note": "n" * 999}))
        self.assertEqual(len(data["title"]), 160)
        self.assertEqual(len(data["rows"]), pa.MAX_ROWS)
        self.assertEqual(len(data["note"]), 300)

    def test_only_https_links_and_no_html_interpretation_needed(self):
        for bad in ("http://x.example", "javascript:alert(1)", "data:text/html,x", "//x.example", ""):
            self.assertNotIn("link", pa.clean_result(json.dumps({"title": "t", "link": {"url": bad}})))
        good = pa.clean_result(json.dumps({"title": "t", "link": {"label": "Ok", "url": "https://x.example/a"}}))
        self.assertEqual(good["link"]["url"], "https://x.example/a")

    def test_garbage_is_refused(self):
        for raw in ("not json", "[]", "123", "{}", json.dumps({"rows": "pas une liste"})):
            self.assertIsNone(pa.clean_result(raw))


if __name__ == "__main__":
    unittest.main()
